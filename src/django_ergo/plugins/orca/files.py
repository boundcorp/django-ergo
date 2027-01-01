# ruff: noqa: SLF001  # Private facade helpers are shared within this package.
"""Worktree file transfers and browser screenshot attachments."""

from __future__ import annotations

import django_ergo.plugins.orca as _orca


class OrcaFiles:
    def worktree_path(self, worktree: str) -> str:
        proc = _orca.subprocess.run(
            self.argv(["worktree", "show", "--worktree", worktree]),
            capture_output=True,
            text=True,
            timeout=self.timeout,
            check=False,
            env=_orca.scrubbed_env(),
        )
        found = (
            _orca._first_path(_orca.json.loads(proc.stdout))
            if proc.returncode == 0 and proc.stdout.strip()
            else None
        )
        if not found:
            msg = f"No worktree {worktree!r}: {(proc.stderr or proc.stdout).strip()[:300]}"
            raise ValueError(msg)
        return found

    def fetch(self, root: str, path: str) -> tuple[str, bytes]:
        """A file inside the worktree at ``root``: its resolved path and bytes."""
        from django_ergo.plugins._common import fetch_file

        return fetch_file(
            root,
            path,
            host=self.files_host,
            limit=self.max_attach_bytes,
            timeout=self.timeout,
        )

    def screenshot(
        self,
        ctx: _orca.ToolContext,
        worktree: str = "",
        page: str = "",
        image_format: str = "png",
    ) -> dict:
        """Capture a browser tab and attach the image to the chat."""
        import base64
        from datetime import UTC
        from datetime import datetime

        from django_ergo.conversation.attachments import save_session_file

        if ctx.session is None:
            msg = "Screenshots go into a chat"
            raise ValueError(msg)
        image_format = "jpeg" if image_format in ("jpg", "jpeg") else "png"
        args = ["screenshot", "--format", image_format]
        if worktree:
            args += ["--worktree", worktree]
        if page:
            args += ["--page", page]
        proc = _orca.subprocess.run(
            self.argv(args),
            capture_output=True,
            text=True,
            timeout=self.timeout,
            check=False,
            env=_orca.scrubbed_env(),
        )
        try:
            payload = _orca.json.loads(proc.stdout)
        except ValueError:
            payload = {}
        data = (payload.get("result") or {}).get("data") if payload.get("ok") else None
        if not data:
            error = (payload.get("error") or {}).get("message") or (
                proc.stderr or proc.stdout
            ).strip()[:500]
            msg = f"Screenshot failed: {error}"
            raise ValueError(msg)
        stamp = datetime.now(tz=UTC).strftime("%Y%m%d-%H%M%S")
        row = save_session_file(
            ctx.session,
            f"screenshot-{stamp}.{'jpg' if image_format == 'jpeg' else 'png'}",
            base64.b64decode(data),
            source="bot",
            metadata={
                "from_orca": {"screenshot": {"worktree": worktree, "page": page}}
            },
        )
        return {"id": str(row.id), "filename": row.filename, "size": row.size}

    def attach(
        self, ctx: _orca.ToolContext, worktree: str, path: str, filename: str = ""
    ) -> dict:
        import posixpath

        from django_ergo.conversation.attachments import save_session_file

        if ctx.session is None:
            msg = "Attachments need a chat"
            raise ValueError(msg)
        resolved, data = self.fetch(self.worktree_path(worktree), path)
        row = save_session_file(
            ctx.session,
            filename or posixpath.basename(resolved),
            data,
            source="bot",
            metadata={"from_orca": {"worktree": worktree, "path": resolved}},
        )
        return {
            "id": str(row.id),
            "filename": row.filename,
            "media_type": row.media_type,
            "size": row.size,
        }

    def push(
        self, root: str, folder: str, name: str, data: bytes | _orca.BinaryIO
    ) -> str:
        """Write ``data`` (bytes, or a binary file streamed in chunks) as
        ``folder/name`` inside the worktree at ``root``; returns its path."""
        import posixpath
        import shlex

        if "/" in name or name in ("", ".", "..") or _orca.is_secret(name):
            msg = f"{name!r} can't be written to a worktree"
            raise ValueError(msg)
        target = posixpath.normpath(
            folder if folder.startswith("/") else posixpath.join(root, folder or ".")
        )
        if target != root.rstrip("/") and not target.startswith(root.rstrip("/") + "/"):
            msg = f"{folder} is outside the worktree"
            raise ValueError(msg)
        script = (
            f"set -e; r=$(realpath -e -- {shlex.quote(root)}); "
            f"mkdir -p -- {shlex.quote(target)}; d=$(realpath -e -- {shlex.quote(target)}); "
            'case "$d" in "$r"|"$r"/*) ;; *) echo "outside the worktree" >&2; exit 3;; esac; '
            f'f="$d"/{shlex.quote(name)}; '
            'test -L "$f" && { echo "refusing to write through a symlink" >&2; exit 5; }; '
            'cat > "$f"; printf "%s" "$f"'
        )
        argv = (
            ["ssh", "-o", "BatchMode=yes", self.files_host, script]
            if self.files_host
            else ["sh", "-c", script]
        )
        if isinstance(data, bytes):
            proc = _orca.subprocess.run(
                argv,
                input=data,
                capture_output=True,
                timeout=self.timeout,
                check=False,
                env=_orca.scrubbed_env(),
            )
            returncode, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
        else:
            returncode, stdout, stderr = self.stream_to(argv, data)
        if returncode:
            err_text = self._decode_output(stderr)
            msg = f"Couldn't write {name}: {err_text.strip()[:300]}"
            raise ValueError(msg)
        return self._decode_output(stdout).strip()

    def stream_to(
        self, argv: list[str], handle: _orca.BinaryIO
    ) -> tuple[int, bytes, bytes]:
        """Run ``argv`` with ``handle`` copied to its stdin in chunks, so a large
        file never sits in memory. The timeout covers the command after the copy."""
        import tempfile

        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            proc = _orca.subprocess.Popen(
                argv,
                stdin=_orca.subprocess.PIPE,
                stdout=out,
                stderr=err,
                env=_orca.scrubbed_env(),
            )
            try:
                with proc.stdin:
                    _orca.shutil.copyfileobj(handle, proc.stdin, 1024 * 1024)
            except BrokenPipeError:
                pass  # the command exited early; its status and stderr say why
            try:
                proc.wait(timeout=self.timeout)
            except _orca.subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise
            out.seek(0)
            err.seek(0)
            return proc.returncode, out.read(), err.read()

    def upload(
        self,
        ctx: _orca.ToolContext,
        worktree: str,
        files: list[str],
        folder: str = "design",
        session_id: str = "",
    ) -> list[dict]:
        """Copy chat files into ``folder`` of a worktree."""
        from django_ergo.conversation.attachments import check_snapshot_access
        from django_ergo.conversation.attachments import find_session_file
        from django_ergo.conversation.models import ConversationSession

        if ctx.session is None:
            msg = "Uploading needs a chat"
            raise ValueError(msg)
        source = ctx.session
        if session_id and session_id != str(ctx.session.id):
            from django_ergo.bots.delegate import delegate_session_readable
            from django_ergo.bots.policy_review import is_restricted_actor

            if is_restricted_actor(ctx):
                msg = "This turn can only upload files from its current room session."
                raise ValueError(msg)
            source = ConversationSession.objects.filter(
                id=session_id, user_id=ctx.session.user_id
            ).first()
            if (
                source is None
                or _orca.closed_to(ctx.bot, source)
                or not delegate_session_readable(ctx, source)
            ):
                msg = f"No chat {session_id} of yours"
                raise ValueError(msg)
        rows = [find_session_file(source, ref) for ref in files]
        for row in rows:
            check_snapshot_access(row, ctx.session, transfer=True)
        root = self.worktree_path(worktree)
        written = []
        for row in rows:
            if row.size > self.max_upload_bytes:
                msg = f"{row.filename} is larger than {self.max_upload_bytes} bytes"
                raise ValueError(msg)
            with row.file.open("rb") as handle:
                path = self.push(root, folder, row.filename, handle)
            written.append({"file": row.filename, "path": path, "size": row.size})
        return written
