import hashlib
import json
import shutil
import subprocess
import sys
import textwrap
import time

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from django_ergo.bots import webhooks

from ergonaut.apps.bots.loading import load_registry
from ergonaut.apps.bots.tests.fakes import fake_registry, say, tool_call

BOT = """
name: kitchen
description: Runs the kitchen
engine: {type: claude}
orchestration: false
tools: [tools/pantry.py]
"""

TOOLS = """
from django_ergo.bots import bot_tool

@bot_tool
def pantry_count(item: str) -> int:
    return 4

@bot_tool(requires_approval=True)
def order(item: str) -> str:
    return f"ordered {item}"
"""


@pytest.fixture
def bot_folder(tmp_path):
    folder = tmp_path / "kitchen"
    (folder / "tools").mkdir(parents=True)
    (folder / "agents.md").write_text("You run the kitchen.")
    (folder / "tools" / "pantry.py").write_text(textwrap.dedent(TOOLS))
    (folder / "bot.yaml").write_text(textwrap.dedent(BOT))
    return folder


@pytest.fixture
def use_bots(bot_folder):
    def install(*responses):
        registry, client = fake_registry(bot_folder, *responses)
        webhooks.set_registry(registry)
        return client

    yield install
    webhooks.set_registry(load_registry)


@pytest.fixture
def cook(client):
    user = get_user_model().objects.create_user("cook", "cook@example.com", "pw")
    response = client.post(
        "/api/auth/login", json.dumps({"username": "cook", "password": "pw"}), content_type="application/json"
    )
    assert response.status_code == 200
    return user


def post(client, url, data=None):
    return client.post(url, json.dumps(data or {}), content_type="application/json")


@pytest.fixture
def immediate_events(settings):
    from ergonaut.apps.bots.tasks import deliver_locked

    settings.DJANGO_ERGO = {**settings.DJANGO_ERGO, "THREAD_MESSAGE_RUNNER": deliver_locked}


@pytest.mark.django_db(transaction=True)
def test_login_required(client):
    assert client.get("/api/bots").status_code == 401
    bad = post(client, "/api/auth/login", {"username": "x", "password": "y"})
    assert bad.status_code == 401


@pytest.mark.django_db(transaction=True)
def test_chat_with_the_root_session_and_drill_into_tools(client, cook, use_bots):
    fake = use_bots(tool_call("pantry_count", {"item": "eggs"}), say("You have 4 eggs.", ["Add eggs to the list"]))

    bots = client.get("/api/bots").json()
    assert bots == [
        {
            "name": "kitchen",
            "description": "Runs the kitchen",
            "icon": "",
            "color": "",
            "orchestration": False,
            "knowledge": False,
            "parent": "",
            "root_session_id": None,
            "chats": [{"name": "main", "description": "", "session_id": None}],
            "message_tags": [],
            "message_tagging_enabled": True,
        }
    ]
    root = post(client, "/api/bots/kitchen/root").json()
    assert root["role"] == "main"
    assert root["title"] == "Main"
    assert client.get("/api/bots").json()[0]["chats"][0]["session_id"] == root["id"]

    turn = post(client, f"/api/sessions/{root['id']}/messages", {"text": "How many eggs?"}).json()
    assert turn["text"] == "You have 4 eggs."
    assert turn["suggestions"] == ["Add eggs to the list"]
    assert turn["type"] == "message"
    assert len(fake.calls) == 2

    detail = client.get(f"/api/sessions/{root['id']}").json()
    blocks = [b for m in detail["messages"] for b in m["blocks"]]
    tool_use = next(b for b in blocks if b["type"] == "tool_use" and b["name"] == "pantry_count")
    assert tool_use["input"] == {"item": "eggs"}
    result = next(b for b in blocks if b["type"] == "tool_result" and b.get("name") == "pantry_count")
    assert result["content"] == "4"
    [call] = detail["calls"]
    assert call["kind"] == "chat_reply"
    assert call["status"] == "completed"
    assert call["response"]["text"] == "You have 4 eggs."

    call_detail = client.get(f"/api/calls/{call['id']}").json()
    assert call_detail["id"] == call["id"]
    assert call_detail["output_tokens"] > 0

    assert client.get("/api/bots").json()[0]["root_session_id"] == root["id"]
    listed = client.get("/api/sessions?q=eggs").json()
    assert [s["id"] for s in listed] == [root["id"]]
    assert client.get("/api/sessions?q=zucchini").json() == []


@pytest.mark.django_db(transaction=True)
def test_bot_page_lists_tools_and_skills_and_threads_follow_orchestration(client, cook, bot_folder, use_bots):
    (bot_folder / "skills").mkdir()
    (bot_folder / "skills" / "meal-planning.md").write_text(
        "---\ndescription: Plan a week of dinners\n---\nLook back 60 days."
    )
    use_bots(say("hi"))
    bot = client.get("/api/bots/kitchen").json()
    assert bot["orchestration"] is False
    assert bot["engine"] == "claude"
    assert bot["instructions"] == "You run the kitchen."
    tools = {t["name"]: t for t in bot["tools"]}
    assert {"pantry_count", "order"} <= set(tools)
    assert "send_reply" not in tools  # the reply format, not a tool
    assert not [name for name in tools if name.startswith("ergo_thread")]  # orchestration is off
    assert tools["order"]["requires_approval"] is True
    assert tools["pantry_count"]["requires_approval"] is False
    skills = {s["name"]: s for s in bot["skills"]}
    assert skills["history"]["always_in"] == ["main", "threads"]
    assert skills["pantry"]["source"] == "tools/pantry.py"
    assert [t["name"] for t in skills["pantry"]["tools"]] == ["pantry_count", "order"]
    assert skills["meal-planning"]["body"] == "Look back 60 days."
    assert skills["meal-planning"]["always_in"] == []

    refused = post(client, "/api/bots/kitchen/threads", {"title": "Nope"})
    assert refused.status_code == 409

    root = post(client, "/api/bots/kitchen/root").json()
    post(client, f"/api/sessions/{root['id']}/messages", {"text": "hi"})
    [call] = client.get(f"/api/sessions/{root['id']}").json()["calls"]
    assert "ergo_skill_load" in call["tools"]
    assert "pantry_count" not in call["tools"]  # a skill, loaded when needed
    assert "send_reply" not in call["tools"]


@pytest.mark.django_db(transaction=True)
def test_threads_and_approvals(client, cook, bot_folder, use_bots):
    (bot_folder / "bot.yaml").write_text(textwrap.dedent(BOT).replace("orchestration: false", "orchestration: true"))
    use_bots(tool_call("order", {"item": "milk"}), say("Ordered milk."))
    thread = post(client, "/api/bots/kitchen/threads", {"title": "Groceries"}).json()
    assert thread["title"] == "Groceries"
    assert thread["parent_id"] is not None

    turn = post(client, f"/api/sessions/{thread['id']}/messages", {"text": "Order milk"}).json()
    assert turn["approvals"] == [{"id": turn["approvals"][0]["id"], "name": "order", "input": {"item": "milk"}}]

    done = post(client, f"/api/sessions/{thread['id']}/approvals", {"approve": True}).json()
    assert done["text"] == "Ordered milk."
    again = post(client, f"/api/sessions/{thread['id']}/approvals", {"approve": True})
    assert again.status_code == 409

    closed = post(client, f"/api/sessions/{thread['id']}/close").json()
    assert closed["status"] == "completed"


@pytest.mark.django_db(transaction=True)
def test_people_only_see_their_own_sessions(client, cook, use_bots):
    use_bots(say("hi"))
    other = get_user_model().objects.create_user("other", "o@example.com", "pw")
    from django_ergo.conversation.models import ConversationSession

    theirs = ConversationSession.objects.create(user=other, bot_name="kitchen", engine_type="claude")
    assert client.get(f"/api/sessions/{theirs.id}").status_code == 404
    assert client.get("/api/sessions").json() == []
    assert post(client, "/api/bots/nobody/root").status_code == 404


@pytest.mark.django_db(transaction=True)
def test_browser_writes_pass_the_csrf_check(use_bots):
    """The web app's flow: fetch the CSRF cookie, log in, then write with the header."""
    from django.test import Client

    use_bots(say("hi"))
    get_user_model().objects.create_user("cook", "cook@example.com", "pw")
    browser = Client(enforce_csrf_checks=True)
    browser.get("/api/auth/csrf")
    token = browser.cookies["csrftoken"].value

    def write(url, data=None):
        return browser.post(
            url, json.dumps(data or {}), content_type="application/json", headers={"X-CSRFToken": token}
        )

    assert write("/api/auth/login", {"username": "cook", "password": "pw"}).status_code == 200
    token = browser.cookies["csrftoken"].value  # rotated on login
    root = write("/api/bots/kitchen/root")
    assert root.status_code == 200, root.content
    turn = write(f"/api/sessions/{root.json()['id']}/messages", {"text": "hello"})
    assert turn.status_code == 200, turn.content
    assert browser.post("/api/bots/kitchen/root").status_code == 403


@pytest.mark.django_db(transaction=True)
def test_rename_session_is_shared_visible_and_preserves_stale_saves(client, cook, use_bots):
    from django_ergo.conversation.models import ConversationSession

    from ergonaut.api.stream import _snapshot

    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()
    url = f"/api/sessions/{root['id']}/title"
    stale = ConversationSession.objects.get(id=root["id"])
    seen = {}
    _snapshot(root["id"], 0, seen)
    assert post(client, url, {"title": "  Family meals  "}).json() == {"title": "Family meals"}
    assert _snapshot(root["id"], 0, seen)[3] == "Family meals"
    assert _snapshot(root["id"], 0, seen)[3] is None
    stale.metadata = {**stale.metadata, "title": "stale generated", "other": "kept"}
    stale.save()
    session = ConversationSession.objects.get(pk=stale.pk)
    assert session.user_title == "Family meals"
    assert session.metadata["other"] == "kept"
    assert client.get(f"/api/sessions/{root['id']}").json()["session"]["title"] == "Family meals"
    assert post(client, f"/api/sessions/{root['id']}/pin", {"pinned": True}).json()["title"] == "Family meals"
    assert client.get("/api/sessions?q=Family").json()[0]["title"] == "Family meals"
    assert client.get("/api/sessions?q=stale%20generated").json() == []
    assert post(client, url, {"title": "Again"}).json() == {"title": "Again"}
    assert client.get(f"/api/sessions/{root['id']}").json()["session"]["title"] == "Again"


@pytest.mark.django_db(transaction=True)
def test_rename_validation_permissions_and_csrf(client, cook, use_bots):
    import uuid

    from django.test import Client
    from django_ergo.conversation.models import ConversationSession

    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()
    url = f"/api/sessions/{root['id']}/title"
    for value in ("", "   ", "x" * 201, "\x00", "\n\t", None, 123):
        assert post(client, url, {"title": value}).status_code == 422
    assert post(client, url, {}).status_code == 422
    assert post(client, url, {"title": "x" * 200}).status_code == 200
    assert post(client, url, {"title": "  First\nSecond\x00\u0085\u2028<script>  "}).json() == {
        "title": "FirstSecond<script>"
    }
    assert client.get(f"/api/sessions/{root['id']}").json()["session"]["title"] == "FirstSecond<script>"
    other = get_user_model().objects.create_user("other-title", password="pw")
    theirs = ConversationSession.objects.create(user=other, bot_name="kitchen", engine_type="claude")
    missing = uuid.uuid4()
    forbidden = post(client, f"/api/sessions/{theirs.pk}/title", {"title": "No"})
    absent = post(client, f"/api/sessions/{missing}/title", {"title": "No"})
    assert forbidden.status_code == absent.status_code == 404
    assert forbidden.content == absent.content
    assert post(client, "/api/sessions/not-a-uuid/title", {"title": "No"}).status_code == 404
    assert post(Client(), url, {"title": "No"}).status_code == 401
    browser = Client(enforce_csrf_checks=True)
    browser.force_login(cook)
    assert post(browser, url, {"title": "No"}).status_code == 403
    browser.get("/api/auth/csrf")
    token = browser.cookies["csrftoken"].value
    response = browser.post(url, json.dumps({"title": "Yes"}), content_type="application/json", HTTP_X_CSRFTOKEN=token)
    assert response.status_code == 200
    cook.is_superuser = True
    cook.save(update_fields=["is_superuser"])
    assert post(client, f"/api/sessions/{theirs.pk}/title", {"title": "Admin"}).status_code == 200
    from ergonaut.apps.users.models import ApiKey

    _, key = ApiKey.issue(cook, "rename")
    api = Client(enforce_csrf_checks=True)
    response = api.post(
        url, json.dumps({"title": "Via key"}), content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {key}"
    )
    assert response.status_code == 200


@pytest.mark.django_db(transaction=True)
def test_inflight_thread_naming_cannot_replace_user_title(client, cook, use_bots, monkeypatch):
    from django_ergo.conversation.models import ConversationSession

    from ergonaut.apps.bots import tasks

    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()
    bot = webhooks.get_registry().get("kitchen")

    async def generated(text, *, user, session):
        # The model call started before the rename and finishes after it.
        await ConversationSession.objects.filter(pk=session.pk).aupdate(user_title="My choice")
        return {"title": "Generated too late"}

    monkeypatch.setattr(bot, "thread_metadata", generated)
    tasks.name_thread(root["id"], "first message")
    session = ConversationSession.objects.get(pk=root["id"])
    assert session.user_title == "My choice"
    assert (session.metadata or {}).get("title") != "Generated too late"
    assert client.get(f"/api/sessions/{root['id']}").json()["session"]["title"] == "My choice"


@pytest.mark.django_db(transaction=True)
def test_browse_a_bots_knowledge_base(client, cook, bot_folder, use_bots):
    kb = bot_folder / "kb"
    (kb / "recipes").mkdir(parents=True)
    (kb / "index.md").write_text("# Kitchen\n\nChocolate Soylent for breakfast most days.")
    (kb / "recipes" / "tacos.md").write_text("# Tacos\n\nTuesdays.")
    use_bots(say("hi"))
    [found] = client.get("/api/bots/kitchen/kbs").json()
    assert found["kind"] == "folder"
    assert found["articles"] == [
        {"path": "index.md", "title": "Kitchen", "root": True},
        {"path": "recipes/tacos.md", "title": "Tacos", "root": False},
    ]
    article = client.get(f"/api/bots/kitchen/kbs/{found['id']}/article?path=recipes/tacos.md").json()
    assert article == {"path": "recipes/tacos.md", "title": "Tacos", "body": "# Tacos\n\nTuesdays."}
    assert client.get(f"/api/bots/kitchen/kbs/{found['id']}/article?path=../bot.yaml").status_code == 404
    assert client.get("/api/bots/kitchen/kbs/nope/article?path=index.md").status_code == 404


@pytest.mark.django_db(transaction=True)
def test_markdown_attachment_download_access_and_original_bytes(client, cook, settings, tmp_path):
    from uuid import uuid4

    from django_ergo.conversation.attachments import save_session_file
    from django_ergo.conversation.models import ConversationSession, ThreadMessage

    settings.MEDIA_ROOT = str(tmp_path / "media")
    other = get_user_model().objects.create_user("other", "other@example.com", "pw")
    here = ConversationSession.objects.create(user=cook, bot_name="kitchen", metadata={"bot_role": "thread"})
    there = ConversationSession.objects.create(user=cook, bot_name="kitchen", metadata={"bot_role": "thread"})
    private = ConversationSession.objects.create(user=other, bot_name="kitchen", metadata={"bot_role": "thread"})
    original = b"# Caf\xc3\xa9\r\n\r\n<script>alert('x')</script>\n\n- **exact**\n"
    own = save_session_file(here, "own.md", original, media_type="text/markdown", source="upload")
    shared = save_session_file(there, "shared.md", original, media_type="text/markdown", source="bot")
    hidden = save_session_file(private, "private.md", original, media_type="text/markdown", source="bot")
    ThreadMessage.objects.create(
        sender_session=there,
        recipient_session=here,
        text="Shared plan",
        metadata={"attachments": [{"id": str(shared.id), "session": str(there.id)}]},
    )
    ThreadMessage.objects.create(
        sender_session=private,
        recipient_session=here,
        text="Inaccessible plan",
        metadata={"attachments": [{"id": str(hidden.id), "session": str(private.id)}]},
    )

    listed = client.get(f"/api/sessions/{here.id}/attachments").json()
    assert any(item["id"] == str(shared.id) and item["shared_from"] for item in listed)
    assert all(item["id"] != str(hidden.id) for item in listed)
    for row in (own, shared):
        response = client.get(f"/api/attachments/{row.id}/download")
        assert response.status_code == 200
        assert response["Content-Type"] == "text/markdown"
        assert "attachment" in response["Content-Disposition"]
        assert b"".join(response.streaming_content) == original

    assert client.get(f"/api/attachments/{hidden.id}/download").status_code == 404
    assert client.get(f"/api/attachments/{uuid4()}/download").status_code == 404
    own.file.storage.delete(own.file.name)
    assert client.get(f"/api/attachments/{own.id}/download").status_code == 404
    client.logout()
    assert client.get(f"/api/attachments/{shared.id}/download").status_code == 401


@pytest.mark.django_db(transaction=True)
def test_upload_list_download_and_delete_session_files(client, cook, use_bots, settings, tmp_path):
    from django.core.files.base import ContentFile
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django_ergo.conversation.models import ConversationSession

    settings.MEDIA_ROOT = str(tmp_path / "media")
    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()
    upload = client.post(
        f"/api/sessions/{root['id']}/attachments",
        {"file": SimpleUploadedFile("pantry.csv", b"item,count\neggs,4\n", content_type="text/csv")},
    )
    assert upload.status_code == 200, upload.content
    settings.ATTACHMENT_UPLOAD_MAX_BYTES = 10
    too_big = client.post(
        f"/api/sessions/{root['id']}/attachments",
        {"file": SimpleUploadedFile("big.bin", b"x" * 11)},
    )
    assert too_big.status_code == 413
    settings.ATTACHMENT_UPLOAD_MAX_BYTES = 200 * 1024 * 1024
    file = upload.json()
    assert (file["filename"], file["source"], file["media_type"], file["size"]) == (
        "pantry.csv",
        "upload",
        "text/csv",
        18,
    )
    listed = client.get(f"/api/sessions/{root['id']}/attachments").json()
    assert [f["id"] for f in listed] == [file["id"]]
    assert listed[0]["archived_at"] is None
    # The upload is streamed to storage, hashed chunk by chunk.
    stored = ConversationSession.objects.get(id=root["id"]).attachments.get()
    assert stored.sha256 == hashlib.sha256(b"item,count\neggs,4\n").hexdigest()
    # A file the bot archived is still listed, marked, for the Files panel's toggle.
    ConversationSession.objects.get(id=root["id"]).attachments.update(archived_at=timezone.now())
    listed = client.get(f"/api/sessions/{root['id']}/attachments").json()
    assert [f["id"] for f in listed] == [file["id"]]
    assert listed[0]["archived_at"]
    download = client.get(f"/api/attachments/{file['id']}/download")
    assert b"".join(download.streaming_content) == b"item,count\neggs,4\n"

    # Audio plays inline, and answers byte ranges so players can seek (Safari needs them).
    clip = client.post(
        f"/api/sessions/{root['id']}/attachments",
        {"file": SimpleUploadedFile("clip.mp3", b"0123456789", content_type="audio/mpeg")},
    ).json()
    url = f"/api/attachments/{clip['id']}/download?inline=true"
    whole = client.get(url)
    assert whole["Accept-Ranges"] == "bytes"
    assert b"".join(whole.streaming_content) == b"0123456789"
    part = client.get(url, HTTP_RANGE="bytes=2-5")
    assert (part.status_code, part.content, part["Content-Range"]) == (206, b"2345", "bytes 2-5/10")
    assert client.get(url, HTTP_RANGE="bytes=7-").content == b"789"
    assert client.get(url, HTTP_RANGE="bytes=-3").content == b"789"
    assert client.get(url, HTTP_RANGE="bytes=20-").status_code == 416
    ConversationSession.objects.get(id=root["id"]).attachments.filter(id=clip["id"]).delete()

    # A row whose file is gone (wiped media) is a 404 that says so, not a 500.
    row = ConversationSession.objects.get(id=root["id"]).attachments.get()
    content = row.file.read()
    row.file.close()
    row.file.storage.delete(row.file.name)
    missing = client.get(f"/api/attachments/{file['id']}/download?inline=true")
    assert missing.status_code == 404
    assert "missing" in missing.json()["detail"]
    row.file.storage.save(row.file.name, ContentFile(content))

    # Someone else can't see it.
    other = get_user_model().objects.create_user("other", "o@example.com", "pw")
    client.force_login(other)
    assert client.get(f"/api/attachments/{file['id']}/download").status_code == 404
    assert client.get(f"/api/sessions/{root['id']}/attachments").status_code == 404

    client.force_login(cook)
    assert client.delete(f"/api/attachments/{file['id']}").status_code == 200
    assert not ConversationSession.objects.get(id=root["id"]).attachments.exists()


@pytest.mark.django_db(transaction=True)
def test_files_shared_from_another_chat_and_image_thumbnails(client, cook, use_bots, settings, tmp_path):
    from io import BytesIO

    from django_ergo.conversation.attachments import save_session_file
    from django_ergo.conversation.models import ConversationSession, ThreadMessage
    from PIL import Image

    settings.MEDIA_ROOT = str(tmp_path / "media")
    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()
    here = ConversationSession.objects.get(id=root["id"])
    there = ConversationSession.objects.create(user=cook, bot_name="kitchen", metadata={"bot_role": "thread"})
    plan = save_session_file(there, "plan.md", b"# Plan", media_type="text/markdown", source="bot")
    picture = BytesIO()
    Image.new("RGB", (1200, 800), "purple").save(picture, "PNG")
    photo = save_session_file(here, "photo.png", picture.getvalue(), media_type="image/png", source="upload")
    ref = {
        "id": str(plan.id),
        "filename": "plan.md",
        "media_type": "text/markdown",
        "size": 6,
        "session": str(there.id),
    }
    ThreadMessage.objects.create(
        sender_session=there,
        recipient_session=here,
        text="Plan attached",
        metadata={
            "attachments": [ref, {"id": "not-a-uuid"}],
            "message_provenance": {"kind": "message", "origin": {"label": "kitchen · Planning"}},
        },
    )

    # A file another chat shared shows here too, marked with where it lives.
    listed = client.get(f"/api/sessions/{root['id']}/attachments").json()
    assert [f["filename"] for f in listed] == ["photo.png", "plan.md"]
    shared = listed[1]
    assert shared["shared_from"]["session_id"] == str(there.id)
    assert shared["shared_from"]["label"] == "kitchen · Planning"
    assert listed[0]["shared_from"] is None
    assert client.get(f"/api/attachments/{shared['id']}/download").status_code == 200

    # Images get a small preview; other files don't.
    assert shared["thumbnail"] == ""
    thumb = client.get(listed[0]["thumbnail"])
    assert thumb.status_code == 200, thumb.content
    assert max(Image.open(BytesIO(thumb.content)).size) == 320
    assert client.get(f"/api/attachments/{plan.id}/thumbnail").status_code == 404

    # Someone else sees neither.
    other = get_user_model().objects.create_user("other", "o@example.com", "pw")
    client.force_login(other)
    assert client.get(f"/api/attachments/{photo.id}/thumbnail").status_code == 404


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
@pytest.mark.django_db(transaction=True)
def test_a_video_preview_is_a_frame_and_a_disguised_playlist_gets_none(client, cook, use_bots, settings, tmp_path):
    import subprocess

    from django_ergo.conversation.attachments import save_session_file
    from django_ergo.conversation.models import ConversationSession

    settings.MEDIA_ROOT = str(tmp_path / "media")
    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()
    session = ConversationSession.objects.get(id=root["id"])
    clip = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=2:size=640x360:rate=10"]
        + ["-pix_fmt", "yuv420p", str(clip)],
        check=True,
    )
    video = save_session_file(session, "clip.mp4", clip.read_bytes(), media_type="video/mp4", source="bot")
    [listed] = client.get(f"/api/sessions/{root['id']}/attachments").json()
    thumb = client.get(listed["thumbnail"])
    assert (thumb.status_code, thumb["Content-Type"]) == (200, "image/jpeg")
    assert thumb.content[:2] == b"\xff\xd8"

    playlist = b"#EXTM3U\n#EXTINF:1,\nfile:///etc/passwd\n"
    fake = save_session_file(session, "evil.mp4", playlist, media_type="video/mp4", source="upload")
    assert client.get(f"/api/attachments/{fake.id}/thumbnail").status_code == 404
    assert video.id != fake.id


@pytest.mark.django_db(transaction=True)
def test_a_queued_turn_returns_at_once(client, cook, use_bots, monkeypatch, settings):
    from ergonaut.apps.bots import tasks

    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()
    queued = []
    monkeypatch.setattr(tasks.run_turn, "delay", lambda *args: queued.append(args) or object())
    settings.CELERY_TASK_ALWAYS_EAGER = False
    response = post(client, f"/api/sessions/{root['id']}/messages", {"text": "Eggs?"})
    assert response.status_code == 200
    assert response.json()["queued"] is True
    assert response.json()["text"] == ""
    # The message waits in the session's inbox for the queued turn.
    assert [(i["text"], i["attachment_ids"]) for i in tasks.drain_inbox(root["id"])] == [("Eggs?", [])]


@pytest.mark.django_db(transaction=True)
def test_run_turn_answers_and_resumes(cook, use_bots):
    from django_ergo.conversation.models import ConversationSession

    from ergonaut.apps.bots.tasks import run_turn

    use_bots(say("Tacos."))
    session = ConversationSession.objects.create(user=cook, bot_name="kitchen", metadata={"bot_role": "root"})
    run_turn(str(session.id), "Dinner?")
    call = session.structured_calls.get()
    assert call.response["text"] == "Tacos."
    run_turn(str(session.id), approve=True)  # nothing waiting: a no-op
    assert session.structured_calls.count() == 1


@pytest.mark.django_db(transaction=True)
def test_only_interactive_messages_receive_authenticated_author(client, cook, use_bots):
    from django.test import Client
    from django_ergo.conversation.models import ConversationSession

    from ergonaut.apps.users.models import ApiKey

    use_bots(say("First."), say("Second."))
    session_id = post(client, "/api/bots/kitchen/root").json()["id"]
    url = f"/api/sessions/{session_id}/messages"
    assert post(client, url, {"text": "Interactive request"}).status_code == 200
    _, key = ApiKey.issue(cook, "automation")
    api = Client()
    assert (
        api.post(
            url,
            json.dumps({"text": "Automated request"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {key}",
        ).status_code
        == 200
    )
    session = ConversationSession.objects.get(id=session_id)
    rows = session.messages.filter(role="user", content_blocks__block_type="text").order_by("sequence")
    first, second = list(rows)
    assert first.author.get("authenticated_by") == "ergonaut_session"
    assert first.author.get("ref") == str(cook.pk)
    assert second.author.get("kind") == "django_user"
    assert second.author.get("ref") == str(cook.pk)
    assert second.author.get("authenticated_by") == "ergonaut_api_key"

    # StructuredCall.metadata persists authenticated message_author for both direct web
    # and API-key/CNC turns, while only direct interactive web gets ergonaut_session.
    calls = list(session.structured_calls.filter(kind="chat_reply").order_by("created_at"))
    assert len(calls) == 2
    assert calls[0].metadata["message_author"]["authenticated_by"] == "ergonaut_session"
    assert calls[0].metadata["message_author"]["ref"] == str(cook.pk)
    assert calls[1].metadata["message_author"]["kind"] == "django_user"
    assert calls[1].metadata["message_author"]["ref"] == str(cook.pk)
    assert calls[1].metadata["message_author"]["authenticated_by"] == "ergonaut_api_key"


@pytest.mark.django_db(transaction=True)
def test_evidence_author_provenance_across_web_api_forwarded_bot_system_and_legacy(
    client, cook, admin_user, use_bots, monkeypatch
):
    from django.contrib.auth import get_user_model
    from django.test import Client
    from django_ergo.bots import messaging
    from django_ergo.conversation.models import ConversationSession

    from ergonaut.apps.bots import tasks
    from ergonaut.apps.bots.tasks import authenticated_author, queue_message
    from ergonaut.apps.users.models import ApiKey

    monkeypatch.setattr(tasks, "start_daemon", lambda fn, *a, **kw: fn(*a, **kw))

    User = get_user_model()
    other = User.objects.create_user(username="other-user", email="other@example.com")
    other_session = ConversationSession.objects.create(user=other, bot_name="kitchen", metadata={"bot_role": "root"})

    use_bots(
        say("Superuser web."),
        say("API key."),
        say("Event."),
        say("Forwarded."),
        say("Bot msg."),
        say("Legacy."),
    )

    # 1. Superuser direct web turn to another user's session keeps superuser identity
    #    without elevating to owner_turn (no authenticated_by: ergonaut_session).
    admin_client = Client()
    admin_client.force_login(admin_user)
    assert (
        post(
            admin_client,
            f"/api/sessions/{other_session.id}/messages",
            {"text": "Admin check"},
        ).status_code
        == 200
    )
    web_call = other_session.structured_calls.filter(kind="chat_reply").latest("created_at")
    assert web_call.metadata["message_author"]["kind"] == "django_user"
    assert web_call.metadata["message_author"]["ref"] == str(admin_user.pk)
    assert "authenticated_by" not in web_call.metadata["message_author"]

    # 2. API-key / remote CNC-style request by admin_user also records django_user identity.
    _, key = ApiKey.issue(admin_user, "cnc-remote")
    api = Client()
    assert (
        api.post(
            f"/api/sessions/{other_session.id}/messages",
            json.dumps({"text": "CNC turn"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {key}",
        ).status_code
        == 200
    )
    api_call = other_session.structured_calls.filter(kind="chat_reply").latest("created_at")
    assert api_call.metadata["message_author"]["kind"] == "django_user"
    assert api_call.metadata["message_author"]["ref"] == str(admin_user.pk)
    assert "authenticated_by" not in api_call.metadata["message_author"]

    # 3. System event never becomes human.
    messaging.send_event(other_session, "Worker completed", source="worker:1", source_label="Worker")
    event_call = other_session.structured_calls.filter(kind="chat_reply").latest("created_at")
    assert event_call.metadata["message_author"]["kind"] == "system"
    assert event_call.metadata["message_provenance"]["kind"] == "event"

    # 4. Forwarded message preserves original author and forwarded provenance.
    sender_session = ConversationSession.objects.create(user=cook, bot_name="kitchen", metadata={"bot_role": "root"})
    forwarded_author = {"kind": "django_user", "ref": str(cook.pk), "display_name": "cook"}
    messaging.send(
        sender_session,
        other_session,
        "Please handle this",
        metadata={
            "forwarded": True,
            "message_author": forwarded_author,
            "message_provenance": {
                "kind": "forwarded",
                "origin": {"session_id": str(sender_session.id), "timestamp": "2026-12-21T00:00:00+00:00"},
            },
        },
    )
    fwd_call = other_session.structured_calls.filter(kind="chat_reply").latest("created_at")
    assert fwd_call.metadata["message_author"] == forwarded_author
    assert fwd_call.metadata["message_provenance"]["kind"] == "forwarded"

    # 4b. Bot-to-bot message stays bot-authored and never becomes human.
    messaging.send(sender_session, other_session, "Bot status report", metadata={"report": True})
    bot_call = other_session.structured_calls.filter(kind="chat_reply").latest("created_at")
    assert bot_call.metadata["message_author"]["kind"] == "bot"
    assert bot_call.metadata["message_author"]["ref"] == "kitchen"
    assert bot_call.metadata["message_provenance"]["kind"] == "report"

    # 5. Backward compatibility: legacy/unattributed or mixed-user inbox batches return None.
    assert authenticated_author([{"text": "legacy"}], other_session) is None
    assert (
        authenticated_author(
            [
                {"text": "a", "authenticated_user_id": str(other.pk)},
                {"text": "b", "author_user_id": str(admin_user.pk)},
            ],
            other_session,
        )
        is None
    )
    # Pre-deploy interactive item (authenticated_user_id only, no author_user_id) still works.
    legacy_interactive = authenticated_author(
        [{"text": "old-web", "authenticated_user_id": str(other.pk)}], other_session
    )
    assert legacy_interactive["authenticated_by"] == "ergonaut_session"
    assert legacy_interactive["ref"] == str(other.pk)
    # Direct queue_message with missing author still runs cleanly (null message_author).
    queue_message(other_session.id, "Unattributed legacy")
    legacy_call = other_session.structured_calls.filter(kind="chat_reply").latest("created_at")
    assert "message_author" not in legacy_call.metadata


@pytest.mark.django_db(transaction=True)
def test_send_message_stale_authorization_header_keeps_ergonaut_session_identity(client, cook, use_bots):
    from django.test import Client
    from django_ergo.conversation.models import ConversationSession

    from ergonaut.apps.users.models import ApiKey

    use_bots(say("Stale bearer."), say("Basic auth."), say("Valid key."))
    session_id = post(client, "/api/bots/kitchen/root").json()["id"]
    url = f"/api/sessions/{session_id}/messages"

    stale_bearer = client.post(
        url,
        json.dumps({"text": "Browser with stale bearer"}),
        content_type="application/json",
        HTTP_AUTHORIZATION="Bearer not-a-valid-key",
    )
    assert stale_bearer.status_code == 200

    basic_header = client.post(
        url,
        json.dumps({"text": "Browser with basic header"}),
        content_type="application/json",
        HTTP_AUTHORIZATION="Basic dXNlcjpwYXNz",
    )
    assert basic_header.status_code == 200

    _, key = ApiKey.issue(cook, "valid-automation")
    api = Client()
    valid_key = api.post(
        url,
        json.dumps({"text": "Automation with valid key"}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {key}",
    )
    assert valid_key.status_code == 200

    session = ConversationSession.objects.get(id=session_id)
    user_rows = list(session.messages.filter(role="user", content_blocks__block_type="text").order_by("sequence"))
    calls = list(session.structured_calls.filter(kind="chat_reply").order_by("created_at"))
    assert len(user_rows) == 3
    assert len(calls) == 3

    for idx in (0, 1):
        assert user_rows[idx].author.get("authenticated_by") == "ergonaut_session"
        assert user_rows[idx].author.get("ref") == str(cook.pk)
        assert calls[idx].metadata["message_author"].get("authenticated_by") == "ergonaut_session"
        assert calls[idx].metadata["message_author"].get("ref") == str(cook.pk)

    assert user_rows[2].author.get("authenticated_by") == "ergonaut_api_key"
    assert user_rows[2].author.get("ref") == str(cook.pk)
    assert calls[2].metadata["message_author"].get("authenticated_by") == "ergonaut_api_key"
    assert calls[2].metadata["message_author"].get("ref") == str(cook.pk)


@pytest.mark.django_db(transaction=True)
def test_files_sent_with_a_message_reach_the_model(client, cook, use_bots, settings, tmp_path):
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django_ergo.conversation.models import ConversationSession

    settings.MEDIA_ROOT = str(tmp_path / "media")
    fake = use_bots(say("A fridge full of eggs."))
    root = post(client, "/api/bots/kitchen/root").json()
    photo = client.post(
        f"/api/sessions/{root['id']}/attachments",
        {"file": SimpleUploadedFile("fridge.png", b"\x89PNGfake", content_type="image/png")},
    ).json()
    sent = post(
        client, f"/api/sessions/{root['id']}/messages", {"text": "What's this?", "attachment_ids": [photo["id"]]}
    )
    assert sent.status_code == 200, sent.content
    assert sent.json()["text"] == "A fridge full of eggs."
    first = fake.calls[0]["messages"]
    assert any(isinstance(m["content"], list) and any(p.get("type") == "image" for p in m["content"]) for m in first)
    session = ConversationSession.objects.get(id=root["id"])
    rows = list(session.attachments.values_list("filename", "source", "message_sequence"))
    assert len(rows) == 1 and rows[0][:2] == ("fridge.png", "message") and rows[0][2] is not None

    other = post(client, f"/api/sessions/{root['id']}/messages", {"text": "x", "attachment_ids": ["nope"]})
    assert other.status_code == 400


@pytest.mark.django_db(transaction=True)
def test_artwork_upload_send_and_download(client, cook, use_bots, settings, tmp_path):
    from io import BytesIO

    from django.core.files.uploadedfile import SimpleUploadedFile
    from django_ergo.conversation.models import ConversationSession
    from PIL import Image

    settings.MEDIA_ROOT = str(tmp_path / "media")
    use_bots(say("Attached."))
    session_id = post(client, "/api/bots/kitchen/root").json()["id"]
    picture = BytesIO()
    Image.new("RGB", (2, 2), "green").save(picture, format="PNG")
    artifacts = {
        "preview.png": (picture.getvalue(), "image/png"),
        "artwork.svg": (b'<svg xmlns="http://www.w3.org/2000/svg"/>', "image/svg+xml"),
    }
    ids = []
    for name, (data, mime) in artifacts.items():
        result = client.post(
            f"/api/sessions/{session_id}/attachments",
            {"file": SimpleUploadedFile(name, data, content_type=mime)},
        )
        assert result.status_code == 200
        ids.append(result.json()["id"])
    sent = post(client, f"/api/sessions/{session_id}/messages", {"text": "Deliverables", "attachment_ids": ids})
    assert sent.status_code == 200
    rows = ConversationSession.objects.get(id=session_id).attachments
    for name, (data, mime) in artifacts.items():
        row = rows.get(filename=name)
        assert row.message_sequence is not None
        assert row.media_type == mime
        response = client.get(f"/api/attachments/{row.id}/download?inline=true")
        assert response["Content-Type"] == mime
        assert b"".join(response.streaming_content) == data
        if name.endswith(".svg"):
            assert response["Content-Security-Policy"].startswith("sandbox")
            download = client.get(f"/api/attachments/{row.id}/download")
            assert "attachment" in download["Content-Disposition"]


@pytest.mark.django_db(transaction=True)
def test_sessions_show_delegated_requests(client, cook, use_bots):
    from django_ergo.conversation.models import ConversationSession, ThreadMessage

    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()
    parent = ConversationSession.objects.get(id=root["id"])
    thread = ConversationSession.objects.create(
        user=cook, bot_name="kitchen", parent=parent, metadata={"bot_role": "thread", "title": "Meals"}
    )
    ThreadMessage.objects.create(
        sender_session=parent, recipient_session=thread, text="Plan Tuesday", status="delivered"
    )

    detail = client.get(f"/api/sessions/{root['id']}").json()
    assert detail["session"]["open_out"] == 1
    assert [(r["direction"], r["other"], r["status"]) for r in detail["requests"]] == [
        ("out", "kitchen · Meals", "delivered")
    ]
    listed = {s["id"]: s for s in client.get("/api/sessions").json()}
    assert (listed[str(thread.id)]["open_in"], listed[root["id"]]["open_out"]) == (1, 1)
    inside = client.get(f"/api/sessions/{thread.id}").json()
    assert [(r["direction"], r["other"]) for r in inside["requests"]] == [("in", "kitchen · Main")]


@pytest.mark.django_db(transaction=True)
def test_a_chat_waiting_on_a_paused_thread_shows_the_approval(client, cook, use_bots):
    from django_ergo.bots import orchestrator
    from django_ergo.conversation.models import ConversationSession, StructuredCall, ThreadMessage

    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()
    parent = ConversationSession.objects.get(id=root["id"])
    thread = ConversationSession.objects.create(
        user=cook, bot_name="kitchen", parent=parent, metadata={"bot_role": "thread", "title": "Meals"}
    )
    ThreadMessage.objects.create(sender_session=parent, recipient_session=thread, text="Order milk", status="waiting")
    approval = {"id": "toolu_1", "name": "order", "input": {"item": "milk"}}
    StructuredCall.objects.create(
        kind="chat_reply",
        session=thread,
        user=cook,
        status="awaiting_approval",
        metadata={"pending_approvals": [approval]},
    )

    detail = client.get(f"/api/sessions/{root['id']}").json()
    [request] = detail["requests"]
    assert (request["direction"], request["status"], request["approvals"]) == ("out", "waiting", [approval])
    listed = {s["id"]: s for s in client.get("/api/sessions").json()}
    waiter = listed[root["id"]]
    assert (waiter["bucket"], waiter["waiting_for"], waiter["attention"]) == ("waiting", "blocked", True)
    assert listed[str(thread.id)]["waiting_for"] == "approval"
    assert orchestrator.thread_status(parent)["blocked_on"] == ["kitchen · Meals"]

    # Answered there, the request is no longer blocked here.
    StructuredCall.objects.filter(session=thread).update(status="completed")
    assert client.get(f"/api/sessions/{root['id']}").json()["requests"][0]["approvals"] == []
    assert {s["id"]: s for s in client.get("/api/sessions").json()}[root["id"]]["waiting_for"] == ""
    assert orchestrator.thread_status(parent)["blocked_on"] == []


@pytest.mark.django_db(transaction=True)
def test_changes_list_and_merge_need_a_manager_and_an_admin(client, cook, use_bots, monkeypatch):
    from ergonaut.api import bots as api

    use_bots(say("hi"))
    assert client.get("/api/bots/kitchen/changes").status_code == 404  # no bot_management

    class FakeManager:
        repo = "/repo"
        mode = "propose_pr"
        merged = []

        def draft_diff(self):
            return "+draft line"

        def pull_requests(self):
            return [{"number": 7, "title": "Add CTO", "url": "u", "headRefName": "b", "author": {"login": "bot"}}]

        def pull_request_diff(self, number):
            return f"diff for {number}"

        def merge_pull_request(self, number):
            self.merged.append(number)
            return f"Merged #{number}."

    fake = FakeManager()
    monkeypatch.setattr(api, "change_manager", lambda bot, user=None: (api.get_bot(bot), fake))
    changes = client.get("/api/bots/kitchen/changes").json()
    assert changes["draft_diff"] == "+draft line"
    assert [(p["number"], p["author"]) for p in changes["pull_requests"]] == [(7, "bot")]
    assert client.get("/api/bots/kitchen/changes/7/diff").json() == {"diff": "diff for 7"}

    assert post(client, "/api/bots/kitchen/changes/7/merge").status_code == 403
    cook.is_superuser = True
    cook.save()
    assert post(client, "/api/bots/kitchen/changes/7/merge").json() == {"result": "Merged #7."}
    assert fake.merged == [7]


@pytest.mark.django_db(transaction=True)
def test_parallel_approvals_answer_each_call(client, cook, bot_folder, use_bots):
    from types import SimpleNamespace

    milk, eggs = tool_call("order", {"item": "milk"}), tool_call("order", {"item": "eggs"})
    both = SimpleNamespace(content=milk.content + eggs.content, stop_reason="tool_use", usage=milk.usage)
    fake = use_bots(both, say("Ordered milk, not eggs."))
    root = post(client, "/api/bots/kitchen/root").json()
    turn = post(client, f"/api/sessions/{root['id']}/messages", {"text": "Order milk and eggs"}).json()
    milk_id, eggs_id = (a["id"] for a in turn["approvals"])
    # Answering one of two is stale: both are sent together.
    one = post(client, f"/api/sessions/{root['id']}/approvals", {"decisions": {milk_id: True}})
    assert one.status_code == 409
    done = post(client, f"/api/sessions/{root['id']}/approvals", {"decisions": {milk_id: True, eggs_id: False}})
    assert done.json()["text"] == "Ordered milk, not eggs."
    results = {b["tool_use_id"]: b["content"] for b in fake.calls[-1]["messages"][-1]["content"]}
    assert "ordered milk" in str(results[milk_id])
    assert "declined" in str(results[eggs_id])


@pytest.mark.django_db(transaction=True)
def test_authenticated_approval_provenance_survives_queue_and_is_per_tool(
    client, cook, bot_folder, use_bots, monkeypatch
):
    from types import SimpleNamespace

    from django.db import connection
    from django_ergo.conversation.models import StructuredCall

    from ergonaut.api import bots as bots_api
    from ergonaut.apps.bots.tasks import run_turn

    (bot_folder / "tools" / "pantry.py").write_text(
        """
import json
from django_ergo.bots import bot_tool

@bot_tool(requires_approval=True, takes_context=True)
def order(ctx, item: str) -> str:
    return json.dumps(ctx.approval_decision)
"""
    )
    milk_call, eggs_call = tool_call("order", {"item": "milk"}), tool_call("order", {"item": "eggs"})
    both = SimpleNamespace(content=milk_call.content + eggs_call.content, stop_reason="tool_use", usage=milk_call.usage)
    fake = use_bots(both, say("Done."))
    root = post(client, "/api/bots/kitchen/root").json()
    turn = post(client, f"/api/sessions/{root['id']}/messages", {"text": "Order milk and eggs"}).json()
    milk, eggs = (item["id"] for item in turn["approvals"])
    call_id = str(StructuredCall.objects.get(session_id=root["id"]).pk)
    queued = {}
    monkeypatch.setattr(bots_api, "queue_turn", lambda session_id, **kwargs: queued.update(kwargs) or True)
    response = post(
        client,
        f"/api/sessions/{root['id']}/approvals",
        {
            "decisions": {milk: True, eggs: False},
            "shown_approvals": turn["approvals"],
            "shown_call_id": call_id,
        },
    )
    assert response.status_code == 200
    call = StructuredCall.objects.get(session_id=root["id"])
    [evidence] = call.metadata["authenticated_approval_decisions"]
    assert evidence["actor_id"] == str(cook.pk)
    assert evidence["call_id"] == str(call.pk)
    assert evidence["decisions"] == {milk: True, eggs: False}
    assert evidence["request"] == {
        "decisions": {milk: True, eggs: False},
        "shown_approvals": turn["approvals"],
        "shown_call_id": call_id,
    }
    # Read from a fresh process against the pytest database, without inheriting
    # request context or the worker's Python state.
    config = connection.settings_dict
    if config["ENGINE"].endswith("postgresql"):
        child = """
import json, sys
import psycopg
from psycopg import sql
data = json.load(sys.stdin)
with psycopg.connect(**data["connection"]) as db, db.cursor() as cursor:
    cursor.execute(
        sql.SQL("SELECT metadata FROM {} WHERE id = %s").format(sql.Identifier(data["table"])),
        (data["call_id"],),
    )
    print(json.dumps(cursor.fetchone()[0]["authenticated_approval_decisions"]))
"""
        db_options = {
            key: config[name]
            for key, name in (
                ("dbname", "NAME"),
                ("user", "USER"),
                ("password", "PASSWORD"),
                ("host", "HOST"),
                ("port", "PORT"),
            )
            if config.get(name)
        }
        persisted = subprocess.check_output(
            [sys.executable, "-c", child],
            input=json.dumps({"connection": db_options, "table": call._meta.db_table, "call_id": str(call.pk)}),
            text=True,
        )
        assert json.loads(persisted) == [evidence]
    # The worker receives only the queued decision id and reloads the evidence
    # from the database, rather than inheriting request-local authentication.
    run_turn(root["id"], **queued)
    results = {block["tool_use_id"]: block["content"] for block in fake.calls[-1]["messages"][-1]["content"]}
    assert json.loads(results[milk]) == {
        "id": evidence["id"],
        "actor_id": str(cook.pk),
        "call_id": str(call.pk),
        "tool_use_id": milk,
    }
    assert "declined" in str(results[eggs])


@pytest.mark.django_db(transaction=True)
def test_unproven_approval_does_not_supply_actor(client, cook, bot_folder, use_bots):
    from django_ergo.conversation.models import ConversationSession

    from ergonaut.apps.bots.tasks import run_turn

    (bot_folder / "tools" / "pantry.py").write_text(
        """
import json
from django_ergo.bots import bot_tool

@bot_tool(requires_approval=True, takes_context=True)
def order(ctx, item: str) -> str:
    return json.dumps(ctx.approval_decision)
"""
    )
    fake = use_bots(tool_call("order", {"item": "milk"}), say("Done."))
    root = post(client, "/api/bots/kitchen/root").json()
    turn = post(client, f"/api/sessions/{root['id']}/messages", {"text": "Order milk"}).json()
    [approval] = turn["approvals"]
    session = ConversationSession.objects.get(pk=root["id"])
    run_turn(str(session.pk), approve=True, approval_ids=[approval["id"]], authenticated_approval_id="not-a-decision")
    assert session.structured_calls.get().status == "awaiting_approval"
    run_turn(str(session.pk), approve=True, approval_ids=[approval["id"]])
    [result] = fake.calls[-1]["messages"][-1]["content"]
    assert json.loads(result["content"]) is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("opt_in", [False, True])
def test_revalidate_exact_current_call_after_policy_change(
    client, cook, bot_folder, use_bots, tmp_path, settings, opt_in
):
    from django_ergo.conversation.models import StructuredCall

    allowed, output = tmp_path / "allowed", tmp_path / "executions"
    (bot_folder / "tools" / "pantry.py").write_text(f"""
from pathlib import Path
from django_ergo.bots import bot_tool
def review(ctx, name, args, tool_id):
    return Path({str(allowed)!r}).exists() and args == {{"item": "milk"}}
@bot_tool(requires_approval=True, auto_approve=review, revalidate_pending={opt_in!r})
def order(item: str) -> str:
    with Path({str(output)!r}).open("a") as f:
        f.write(item + "\\n")
    return "ordered " + item
""")
    use_bots(tool_call("order", {"item": "milk"}), say("Done."))
    root = post(client, "/api/bots/kitchen/root").json()
    turn = post(client, f"/api/sessions/{root['id']}/messages", {"text": "Order milk"}).json()
    call = StructuredCall.objects.get(session_id=root["id"])
    endpoint = f"/api/sessions/{root['id']}/approvals/revalidate"
    request = {"call_id": str(call.pk), "shown_approvals": turn["approvals"]}
    settings.CELERY_TASK_ALWAYS_EAGER = True
    assert post(client, endpoint, request).status_code == 200
    call.refresh_from_db()
    assert call.status == "awaiting_approval" and not output.exists()
    from datetime import timedelta

    old = StructuredCall.objects.create(
        session_id=root["id"],
        user=cook,
        kind="chat_reply",
        request="superseded",
        status="awaiting_approval",
        metadata={"pending_approvals": [{"id": "old", "name": "order", "input": {"item": "old"}}]},
    )
    StructuredCall.objects.filter(pk=old.pk).update(created_at=call.created_at - timedelta(seconds=1))
    allowed.touch()
    assert post(client, endpoint, {**request, "call_id": "stale"}).status_code == 409
    assert post(client, endpoint, request).status_code == 200
    call.refresh_from_db()
    if not opt_in:
        assert call.status == "awaiting_approval" and not output.exists()
        return
    assert call.status == "completed"
    assert output.read_text().splitlines() == ["milk"]
    assert post(client, endpoint, request).status_code == 409
    assert output.read_text().splitlines() == ["milk"]


@pytest.mark.django_db(transaction=True)
def test_revalidation_rejects_mixed_scope_and_superseded_call(client, cook, bot_folder, use_bots, tmp_path, settings):
    from types import SimpleNamespace

    from django_ergo.conversation.models import StructuredCall

    allowed, output = tmp_path / "allowed", tmp_path / "executions"
    (bot_folder / "tools" / "pantry.py").write_text(f"""
from pathlib import Path
from django_ergo.bots import bot_tool
def review(ctx, name, args, tool_id):
    return Path({str(allowed)!r}).exists() and (args == {{"item": "milk"}} or Path({str(allowed)!r}).read_text() == "all")
@bot_tool(requires_approval=True, auto_approve=review, revalidate_pending=True)
def order(item: str) -> str:
    Path({str(output)!r}).write_text(item)
    return item
""")
    milk, eggs = tool_call("order", {"item": "milk"}), tool_call("order", {"item": "eggs"})
    both = SimpleNamespace(content=milk.content + eggs.content, stop_reason="tool_use", usage=milk.usage)
    use_bots(both, say("Done."))
    root = post(client, "/api/bots/kitchen/root").json()
    turn = post(client, f"/api/sessions/{root['id']}/messages", {"text": "Order both"}).json()
    call = StructuredCall.objects.get(session_id=root["id"])
    request = {"call_id": str(call.pk), "shown_approvals": turn["approvals"]}
    endpoint = f"/api/sessions/{root['id']}/approvals/revalidate"
    settings.CELERY_TASK_ALWAYS_EAGER = True
    allowed.touch()
    assert post(client, endpoint, request).status_code == 200
    call.refresh_from_db()
    assert call.status == "awaiting_approval" and not output.exists()
    allowed.write_text("all")
    StructuredCall.objects.create(
        session_id=root["id"], user=cook, kind="chat_reply", request="later", status="completed"
    )
    assert post(client, endpoint, request).status_code == 409
    call.refresh_from_db()
    assert call.status == "awaiting_approval" and not output.exists()


@pytest.mark.django_db(transaction=True)
def test_revalidation_claim_is_one_shot_under_postgres(client, cook, use_bots):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import connection, connections
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.structured import _claim_pending_review

    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL row locking")
    use_bots(tool_call("order", {"item": "milk"}), say("Done."))
    root = post(client, "/api/bots/kitchen/root").json()
    post(client, f"/api/sessions/{root['id']}/messages", {"text": "Order milk"})
    call = StructuredCall.objects.get(session_id=root["id"])
    pending = call.metadata["pending_approvals"]
    barrier = Barrier(2)

    def claim():
        try:
            barrier.wait(timeout=5)
            return _claim_pending_review(call, pending, timezone.now())
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: claim(), range(2)))
    assert sorted(results) == [False, True]


@pytest.mark.django_db(transaction=True)
def test_approval_rejects_changed_arguments_since_display(client, cook, use_bots):
    from django_ergo.conversation.models import StructuredCall

    use_bots(tool_call("order", {"item": "milk"}), say("Done."))
    root = post(client, "/api/bots/kitchen/root").json()
    turn = post(client, f"/api/sessions/{root['id']}/messages", {"text": "Order milk"}).json()
    call = StructuredCall.objects.get(session_id=root["id"])
    call.metadata["pending_approvals"][0]["input"]["item"] = "eggs"
    call.save(update_fields=["metadata"])
    response = post(
        client,
        f"/api/sessions/{root['id']}/approvals",
        {
            "decisions": {turn["approvals"][0]["id"]: True},
            "shown_approvals": turn["approvals"],
            "shown_call_id": str(call.pk),
        },
    )
    assert response.status_code == 409
    call.refresh_from_db()
    assert call.status == "awaiting_approval"
    assert not call.metadata.get("authenticated_approval_decisions")


@pytest.mark.django_db(transaction=True)
def test_authenticated_approval_refuses_changed_pending_call(client, cook, use_bots, monkeypatch):
    from django_ergo.conversation.models import StructuredCall

    from ergonaut.api import bots as bots_api
    from ergonaut.apps.bots.tasks import run_turn

    use_bots(tool_call("order", {"item": "milk"}), say("Done."))
    root = post(client, "/api/bots/kitchen/root").json()
    turn = post(client, f"/api/sessions/{root['id']}/messages", {"text": "Order milk"}).json()
    queued = {}
    monkeypatch.setattr(bots_api, "queue_turn", lambda session_id, **kwargs: queued.update(kwargs) or True)
    assert (
        post(
            client,
            f"/api/sessions/{root['id']}/approvals",
            {"approval_ids": [turn["approvals"][0]["id"]], "approve": True},
        ).status_code
        == 200
    )
    call = StructuredCall.objects.get(session_id=root["id"])
    call.metadata["pending_approvals"][0]["input"]["item"] = "eggs"
    call.save(update_fields=["metadata"])
    run_turn(root["id"], **queued)
    call.refresh_from_db()
    assert call.status == "awaiting_approval"
    call.metadata["pending_approvals"][0]["input"]["item"] = "milk"
    call.save(update_fields=["metadata"])
    queued["approve"] = False
    run_turn(root["id"], **queued)
    call.refresh_from_db()
    assert call.status == "awaiting_approval"


@pytest.mark.django_db(transaction=True)
def test_decision_actor_is_authenticated_approver_not_session_owner(client, cook, use_bots, monkeypatch):
    from django_ergo.conversation.models import StructuredCall

    from ergonaut.api import bots as bots_api

    use_bots(tool_call("order", {"item": "milk"}), say("Done."))
    root = post(client, "/api/bots/kitchen/root").json()
    turn = post(client, f"/api/sessions/{root['id']}/messages", {"text": "Order milk"}).json()
    post(client, "/api/auth/logout")
    endpoint = f"/api/sessions/{root['id']}/approvals"
    assert post(client, endpoint, {"approve": True}).status_code == 401
    call = StructuredCall.objects.get(session_id=root["id"])
    assert "authenticated_approval_decisions" not in call.metadata

    admin = get_user_model().objects.create_superuser("admin", "admin@example.com", "pw")
    assert post(client, "/api/auth/login", {"username": "admin", "password": "pw"}).status_code == 200
    monkeypatch.setattr(bots_api, "queue_turn", lambda session_id, **kwargs: True)
    assert post(client, endpoint, {"approve": True, "approval_ids": [turn["approvals"][0]["id"]]}).status_code == 200
    call.refresh_from_db()
    [evidence] = call.metadata["authenticated_approval_decisions"]
    assert evidence["actor_id"] == str(admin.pk)
    assert evidence["actor_id"] != str(cook.pk)


@pytest.mark.django_db(transaction=True)
def test_approval_without_ids_preserves_submitted_request(client, cook, use_bots, monkeypatch):
    from django_ergo.conversation.models import StructuredCall

    from ergonaut.api import bots as bots_api

    use_bots(tool_call("order", {"item": "milk"}), say("Done."))
    root = post(client, "/api/bots/kitchen/root").json()
    turn = post(client, f"/api/sessions/{root['id']}/messages", {"text": "Order milk"}).json()
    monkeypatch.setattr(bots_api, "queue_turn", lambda session_id, **kwargs: True)
    assert post(client, f"/api/sessions/{root['id']}/approvals", {"approve": True}).status_code == 200
    [evidence] = StructuredCall.objects.get(session_id=root["id"]).metadata["authenticated_approval_decisions"]
    assert evidence["request"] == {"approve": True}
    assert evidence["decisions"] == {turn["approvals"][0]["id"]: True}
    assert evidence["actor_id"] == str(cook.pk)


@pytest.mark.django_db(transaction=True)
def test_stale_approvals_bad_ids_and_bot_access(client, cook, bot_folder, use_bots):
    from django_ergo.conversation.models import ConversationSession

    use_bots(tool_call("order", {"item": "milk"}), say("Ordered milk."))
    root = post(client, "/api/bots/kitchen/root").json()
    turn = post(client, f"/api/sessions/{root['id']}/messages", {"text": "Order milk"}).json()
    shown = [a["id"] for a in turn["approvals"]]
    stale = post(client, f"/api/sessions/{root['id']}/approvals", {"approve": True, "approval_ids": ["old"]})
    assert stale.status_code == 409
    ok = post(client, f"/api/sessions/{root['id']}/approvals", {"approve": True, "approval_ids": shown})
    assert ok.json()["text"] == "Ordered milk."

    assert client.get("/api/sessions/not-a-uuid").status_code == 404
    assert post(client, "/api/sessions/not-a-uuid/messages", {"text": "hi"}).status_code == 404
    assert client.get("/api/attachments/nope/download").status_code == 404

    # permissions.users limits who may use a bot.
    (bot_folder / "bot.yaml").write_text(BOT + "permissions: {users: [someone-else]}\n")
    use_bots(say("hi"))
    assert client.get("/api/bots/kitchen").status_code == 404
    assert [b["name"] for b in client.get("/api/bots").json()] == []
    assert ConversationSession.objects.filter(bot_name="kitchen").count() == 1


@pytest.mark.django_db(transaction=True)
def test_a_turn_that_fails_early_is_recorded(cook, use_bots, monkeypatch):
    from django_ergo.conversation.models import ConversationSession

    from ergonaut.apps.bots.tasks import run_turn

    use_bots(say("never"))
    session = ConversationSession.objects.create(user=cook, bot_name="kitchen", metadata={"bot_role": "root"})
    from django_ergo.bots.runtime import Bot

    def broken(self, *args, **kwargs):
        msg = "no API key"
        raise RuntimeError(msg)

    monkeypatch.setattr(Bot, "make_engine", broken)
    run_turn(str(session.id), "Dinner?")
    call = session.structured_calls.get()
    assert (call.status, call.request) == ("failed", "Dinner?")
    assert "no API key" in call.error


@pytest.mark.django_db(transaction=True)
def test_bot_page_lists_schedules(client, cook, bot_folder, use_bots):
    (bot_folder / "bot.yaml").write_text(
        BOT + 'schedules:\n  - {name: plan, cron: "0 17 * * sun", message: Plan dinners, to: new}\n'
    )
    use_bots(say("hi"))
    [schedule] = client.get("/api/bots/kitchen").json()["schedules"]
    assert (schedule["name"], schedule["cron"], schedule["enabled"]) == ("plan", "0 17 * * sun", True)
    [action] = schedule["actions"]
    assert (action["kind"], action["to"], action["thread_title"]) == ("prompt", "thread", "plan %b %d")
    assert schedule["next_run"]
    assert (schedule["id"], schedule["continuity"], schedule["continuity_runs"]) == ("plan", False, 5)

    (bot_folder / "bot.yaml").write_text(
        BOT
        + 'schedules:\n  - {id: plan-key, name: Plan, cron: "0 17 * * sun", message: Plan, to: new,'
        + " continuity: true, continuity_runs: 3}\n"
    )
    use_bots(say("hi"))
    [schedule] = client.get("/api/bots/kitchen").json()["schedules"]
    assert (schedule["id"], schedule["continuity"], schedule["continuity_runs"]) == ("plan-key", True, 3)


@pytest.mark.django_db(transaction=True)
def test_named_chats_open_from_the_api(client, cook, bot_folder, use_bots):
    from django_ergo.conversation.models import ConversationSession

    (bot_folder / "bot.yaml").write_text(BOT + "chats:\n  reports: {description: Weekly reports}\n")
    use_bots(say("hi"))
    [bot] = client.get("/api/bots").json()
    assert [(c["name"], c["session_id"]) for c in bot["chats"]] == [("main", None), ("reports", None)]
    opened = post(client, "/api/bots/kitchen/chats/reports").json()
    assert (opened["role"], opened["title"]) == ("chat", "Weekly reports")
    assert post(client, "/api/bots/kitchen/chats/reports").json()["id"] == opened["id"]
    ConversationSession.objects.create(user=cook, bot_name="kitchen", metadata={"bot_role": "chat", "chat": "reports"})
    assert post(client, "/api/bots/kitchen/chats/reports").json()["id"] == opened["id"]
    assert post(client, "/api/bots/kitchen/chats/nope").status_code == 404
    [bot] = client.get("/api/bots").json()
    assert bot["chats"][1]["session_id"] == opened["id"]


@pytest.mark.django_db(transaction=True)
def test_retired_named_chat_is_hidden_from_navigation_but_remains_accessible(
    client, cook, bot_folder, use_bots, settings, tmp_path
):
    from django_ergo.conversation.attachments import save_session_file
    from django_ergo.conversation.models import ConversationSession

    settings.MEDIA_ROOT = str(tmp_path / "media")
    (bot_folder / "pages").mkdir()
    (bot_folder / "pages" / "reports.jhtml").write_text("<p>Reports</p>")
    (bot_folder / "bot.yaml").write_text(
        BOT + "chats:\n  reports: {description: Weekly reports, pins: [pages/reports.jhtml]}\n"
    )
    use_bots(say("hi"))
    main = post(client, "/api/bots/kitchen/root").json()
    reports = post(client, "/api/bots/kitchen/chats/reports").json()
    post(client, f"/api/sessions/{reports['id']}/pin", {"pinned": True})
    attachment = save_session_file(
        ConversationSession.objects.get(id=reports["id"]), "report.txt", b"report", source="bot"
    )
    post(client, f"/api/attachments/{attachment.id}/pin", {"pinned": True})
    assert [pin["name"] for pin in client.get("/api/pins").json()[reports["id"]]] == [
        "reports.jhtml",
        "report.txt",
    ]
    thread = ConversationSession.objects.create(
        user=cook, bot_name="kitchen", parent_id=reports["id"], metadata={"bot_role": "thread", "chat": "reports"}
    )

    (bot_folder / "bot.yaml").write_text(
        BOT + "chats:\n  reports: {description: Weekly reports, retired: true, pins: [pages/reports.jhtml]}\n"
        "  active: {}\n"
    )
    use_bots(say("hi"))
    [bot] = client.get("/api/bots").json()
    assert [chat["name"] for chat in bot["chats"]] == ["main", "active"]
    assert bot["root_session_id"] == main["id"]
    listed = {s["id"] for s in client.get("/api/sessions").json()}
    assert reports["id"] not in listed
    assert main["id"] in listed
    assert str(thread.id) in listed
    assert client.get(f"/api/sessions/{reports['id']}").json()["session"]["id"] == reports["id"]
    assert reports["id"] not in client.get("/api/pins").json()
    assert [pin["name"] for pin in client.get(f"/api/sessions/{reports['id']}/pins").json()] == [
        "reports.jhtml",
        "report.txt",
    ]
    reopened = post(client, "/api/bots/kitchen/chats/reports").json()
    assert reopened["id"] == reports["id"]
    assert reopened["pinned"] is True

    (bot_folder / "bot.yaml").write_text(BOT + "chats:\n  reports: {description: Weekly reports}\n")
    use_bots(say("hi"))
    [bot] = client.get("/api/bots").json()
    assert bot["chats"][1]["session_id"] == reports["id"]
    assert reports["id"] in [s["id"] for s in client.get("/api/sessions").json()]
    assert reports["id"] in client.get("/api/pins").json()


@pytest.mark.django_db(transaction=True)
def test_pins_bot_files_and_live_pages(client, cook, bot_folder, use_bots, settings, tmp_path):
    from django_ergo.conversation.attachments import save_session_file
    from django_ergo.conversation.models import ConversationSession

    settings.MEDIA_ROOT = str(tmp_path / "media")
    (bot_folder / "bot.yaml").write_text(BOT + "chats:\n  main: {pins: [pages/home.jhtml]}\n")
    (bot_folder / "pages").mkdir()
    (bot_folder / "pages" / "home.jhtml").write_text("<p>Hello {{ user.username }} from {{ bot.name }}</p>")
    (bot_folder / "pages" / "app.mjs").write_text("export const x = 1\n")
    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()
    session = ConversationSession.objects.get(id=root["id"])
    page = save_session_file(session, "board.jhtml", b"<b>{{ 6 * 7 }}</b>", source="bot", metadata={"title": "Board"})
    save_session_file(session, "evil.jhtml", b"{{ ''.__class__.__mro__ }}", source="bot")

    assert [p["url"] for p in client.get(f"/api/sessions/{root['id']}/pins").json()] == [
        "/api/bots/kitchen/files/pages/home.jhtml"
    ]
    pinned = post(client, f"/api/attachments/{page.id}/pin", {"pinned": True}).json()
    assert pinned["pinned"]
    pins = client.get(f"/api/sessions/{root['id']}/pins").json()
    assert [(p["kind"], p["name"]) for p in pins] == [("bot_file", "home.jhtml"), ("file", "Board")]
    assert [p["name"] for p in client.get("/api/pins").json()[root["id"]]] == ["home.jhtml", "Board"]

    # Pins take a title and an icon: in bot.yaml, and on a chat file.
    (bot_folder / "bot.yaml").write_text(
        BOT + 'chats:\n  main: {pins: [{path: pages/home.jhtml, title: Home, icon: "🏡"}]}\n'
    )
    use_bots(say("hi"))
    post(client, f"/api/attachments/{page.id}/pin", {"pinned": True, "icon": "📋"})
    labelled = client.get(f"/api/sessions/{root['id']}/pins").json()
    assert [(p["name"], p["icon"], p.get("path")) for p in labelled] == [
        ("Home", "🏡", "pages/home.jhtml"),
        ("Board", "📋", None),
    ]
    assert [(p["name"], p["icon"], p["filename"]) for p in client.get("/api/pins").json()[root["id"]]] == [
        ("Home", "🏡", "home.jhtml"),
        ("Board", "📋", "board.jhtml"),
    ]

    # A bot-folder page renders sandboxed, like a chat's; assets come as files; code and config don't.
    home = client.get("/api/bots/kitchen/files/pages/home.jhtml")
    assert b"Hello cook from kitchen" in home.content
    assert home["Content-Security-Policy"].startswith("sandbox allow-scripts")
    assert home["X-Frame-Options"] == "SAMEORIGIN"
    assert client.get("/api/bots/kitchen/files/pages/app.mjs")["Content-Type"] == "text/javascript"
    assert "Content-Security-Policy" not in client.get("/api/bots/kitchen/files/pages/app.mjs")
    # A plain HTML file is a document too: sandboxed, never run with the viewer's login.
    (bot_folder / "pages" / "raw.html").write_text("<script>fetch('/api/sessions')</script>")
    raw = client.get("/api/bots/kitchen/files/pages/raw.html")
    assert raw.status_code == 200
    assert raw["Content-Security-Policy"].startswith("sandbox allow-scripts")
    for blocked in ("bot.yaml", "tools/pantry.py", "../kitchen/bot.yaml", "pages/nope.jhtml"):
        assert client.get(f"/api/bots/kitchen/files/{blocked}").status_code == 404

    # A page the bot wrote renders live, sandboxed into its own origin.
    board = client.get(pins[1]["url"])
    assert b"<b>42</b>" in board.content
    assert board["Content-Security-Policy"].startswith("sandbox allow-scripts")
    evil = client.get(f"/api/attachments/{session.attachments.get(filename='evil.jhtml').id}/download?inline=true")
    assert b"couldn&#39;t render" in evil.content or b"couldn't render" in evil.content

    other = get_user_model().objects.create_user("other", "o@example.com", "pw")
    client.force_login(other)
    assert client.get(f"/api/sessions/{root['id']}/pins").status_code == 404
    assert client.get(pins[1]["url"]).status_code == 404


@pytest.mark.django_db(transaction=True)
def test_files_open_in_the_viewer_by_kind(client, cook, use_bots, settings, tmp_path):
    from django_ergo.conversation.attachments import save_session_file
    from django_ergo.conversation.models import ConversationSession

    settings.MEDIA_ROOT = str(tmp_path / "media")
    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()
    session = ConversationSession.objects.get(id=root["id"])
    files = {
        "notes.md": b"# Plan\n\n<script>x</script> **bold**",
        "pantry.csv": b"item,count\neggs,4\n",
        "data.json": b'{"a": [1, 2]}',
        "photo.png": b"\x89PNG\r\n",
        "drawing.svg": b"<svg xmlns='http://www.w3.org/2000/svg'/>",
        "receipt.pdf": b"%PDF-1.4",
        "blob.bin": b"\x00\x01",
    }
    rows = {name: save_session_file(session, name, data, source="upload") for name, data in files.items()}
    listed = {f["filename"]: f["view"] for f in client.get(f"/api/sessions/{root['id']}/attachments").json()}
    assert listed == {
        "notes.md": "markdown",
        "pantry.csv": "csv",
        "data.json": "json",
        "photo.png": "image",
        "drawing.svg": "image",
        "receipt.pdf": "pdf",
        "blob.bin": "",
    }

    def view(name):
        return client.get(f"/api/attachments/{rows[name].id}/download?inline=true")

    md = view("notes.md")
    assert b"<h1>Plan</h1>" in md.content and b"<strong>bold</strong>" in md.content
    assert b"<script>x</script>" not in md.content
    assert md["Content-Security-Policy"].startswith("sandbox")
    assert b"<td>eggs</td>" in view("pantry.csv").content
    assert b"&#34;a&#34;: [\n    1" in view("data.json").content  # pretty-printed, escaped
    for name in ("photo.png", "receipt.pdf"):
        response = view(name)
        assert "attachment" not in response.get("Content-Disposition", "")
        assert response["X-Frame-Options"] == "SAMEORIGIN"
    assert view("drawing.svg")["Content-Security-Policy"].startswith("sandbox")
    assert "attachment" in view("blob.bin")["Content-Disposition"]


@pytest.mark.django_db(transaction=True)
def test_admins_browse_the_bot_folder(client, cook, bot_folder, use_bots):
    (bot_folder / ".env").write_text("TOKEN=x")
    (bot_folder / "tools" / "__pycache__").mkdir()
    (bot_folder / "tools" / "__pycache__" / "pantry.pyc").write_bytes(b"\x00")
    (bot_folder / "logo.png").write_bytes(b"\x89PNG\r\n\x00")
    use_bots(say("hi"))
    assert client.get("/api/bots/kitchen/tree").status_code == 403

    cook.is_superuser = True
    cook.save()
    paths = [f["path"] for f in client.get("/api/bots/kitchen/tree").json()["files"]]
    assert paths == ["agents.md", "bot.yaml", "logo.png", "tools/pantry.py"]

    source = client.get("/api/bots/kitchen/source/tools/pantry.py").json()
    assert "def pantry_count" in source["text"] and source["url"] == ""
    logo = client.get("/api/bots/kitchen/source/logo.png").json()
    assert logo["text"] is None and logo["url"] == "/api/bots/kitchen/files/logo.png"
    for blocked in (".env", "../kitchen/.env", "tools/__pycache__/pantry.pyc", "nope.py"):
        assert client.get(f"/api/bots/kitchen/source/{blocked}").status_code == 404


@pytest.mark.django_db(transaction=True)
def test_files_show_the_draft_and_pull_requests_with_diffs(client, cook, bot_folder, use_bots, tmp_path, monkeypatch):
    import subprocess

    from ergonaut.api import bots as api

    for key in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(key, "Test")
    for key in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(key, "test@example.com")

    def git(cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

    (bot_folder / "bot.yaml").write_text(BOT + "plugins:\n  - {name: bot_management, mode: propose_pr}\n")
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(remote))
    git(bot_folder, "init", "-b", "main")
    git(bot_folder, "add", "-A")
    git(bot_folder, "commit", "-m", "init")
    git(bot_folder, "remote", "add", "origin", str(remote))
    git(bot_folder, "push", "-u", "origin", "main")
    # A pull request: another clone pushes a branch to refs/pull/9/head, as GitHub does.
    other = tmp_path / "other"
    git(tmp_path, "clone", str(remote), str(other))
    (other / "agents.md").write_text("You run the kitchen. Be brief.")
    git(other, "commit", "-am", "brief")
    git(other, "push", "origin", "HEAD:refs/pull/9/head")

    use_bots(say("hi"))
    cook.is_superuser = True
    cook.save()
    _, plugin = api.change_manager("kitchen", cook)
    plugin.write("tools/pantry.py", (bot_folder / "tools" / "pantry.py").read_text() + "\n# draft edit\n")
    plugin.write("notes.md", "new file")
    monkeypatch.setattr(
        type(plugin),
        "pull_requests",
        lambda self: [{"number": 9, "title": "Be brief", "url": "u", "files": [{"path": "agents.md"}]}],
    )

    proposals = client.get("/api/bots/kitchen/proposals").json()["proposals"]
    assert [(p["version"], p["changed"]) for p in proposals] == [
        ("draft", {"notes.md": "A", "tools/pantry.py": "M"}),
        ("pr-9", {"agents.md": "M"}),
    ]

    plugin.diff()  # marks new files --intent-to-add, as the bot's own diff does
    assert client.get("/api/bots/kitchen/proposals").json()["proposals"][0]["changed"]["notes.md"] == "A"
    draft = {f["path"]: f["status"] for f in client.get("/api/bots/kitchen/tree?version=draft").json()["files"]}
    assert draft["tools/pantry.py"] == "M" and draft["notes.md"] == "A" and draft["agents.md"] == ""
    source = client.get("/api/bots/kitchen/source/tools/pantry.py?version=draft").json()
    assert "+# draft edit" in source["diff"] and "# draft edit" in source["text"]
    added = client.get("/api/bots/kitchen/source/notes.md?version=draft").json()
    assert added["diff"].startswith("--- /dev/null")

    pr = {f["path"]: f["status"] for f in client.get("/api/bots/kitchen/tree?version=pr-9").json()["files"]}
    assert pr["agents.md"] == "M" and "notes.md" not in pr
    brief = client.get("/api/bots/kitchen/source/agents.md?version=pr-9").json()
    assert "-You run the kitchen." in brief["diff"] and "+You run the kitchen. Be brief." in brief["diff"]

    # The live view is untouched, and versions are checked.
    assert "# draft edit" not in client.get("/api/bots/kitchen/source/tools/pantry.py").json()["text"]
    assert client.get("/api/bots/kitchen/tree?version=../x").status_code == 400


@pytest.mark.django_db(transaction=True)
def test_a_thread_started_from_a_message_gets_a_generated_title(client, cook, bot_folder, use_bots, monkeypatch):
    from django_ergo.conversation.models import ConversationSession

    from ergonaut.apps.bots import tasks

    (bot_folder / "bot.yaml").write_text(textwrap.dedent(BOT).replace("orchestration: false", "orchestration: true"))
    use_bots(tool_call("submit_output", {"title": "Weekly grocery order"}))
    monkeypatch.setattr(tasks, "queue_thread_naming", tasks.name_thread)  # run it now
    message = "Can you put together the grocery order for this week, the usual plus oat milk?"
    thread = post(client, "/api/bots/kitchen/threads", {"message": message}).json()
    assert thread["parent_id"] is not None
    # Created with a provisional title from the message, then named by the model.
    session = ConversationSession.objects.get(id=thread["id"])
    assert session.metadata["title"] == "Weekly grocery order"
    assert session.metadata["bot_role"] == "thread"
    from django_ergo.conversation.models import StructuredCall

    naming = StructuredCall.objects.get(kind="new_thread_metadata")
    assert (naming.status, naming.request) == ("completed", message)
    assert post(client, "/api/bots/kitchen/threads", {"title": "Groceries"}).json()["title"] == "Groceries"
    assert StructuredCall.objects.filter(kind="new_thread_metadata").count() == 1  # a given title isn't regenerated


@pytest.mark.django_db(transaction=True)
def test_sessions_say_when_a_turn_is_running(client, cook, use_bots):
    from django.utils import timezone
    from django_ergo.conversation.models import StructuredCall

    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()

    def busy():
        return {s["id"]: s["busy"] for s in client.get("/api/sessions").json()}[root["id"]]

    assert busy() is False
    call = StructuredCall.objects.create(kind="chat_reply", session_id=root["id"], user=cook, status="in_progress")
    assert busy() is True
    # A call stuck "in progress" for longer than any turn is a crashed worker, not a busy chat.
    StructuredCall.objects.filter(pk=call.pk).update(updated_at=timezone.now() - timezone.timedelta(hours=1))
    assert busy() is False
    StructuredCall.objects.filter(pk=call.pk).update(status="completed", updated_at=timezone.now())
    assert busy() is False


@pytest.mark.django_db(transaction=True)
def test_running_workers_show_in_the_chat_and_keep_it_busy(client, cook, use_bots, monkeypatch):
    from django.utils import timezone
    from django_ergo.conversation.models import Worker

    from ergonaut.apps.bots import tasks

    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()
    worker = Worker.objects.create(
        session_id=root["id"],
        bot_name="kitchen",
        title="Fix footer",
        function="orca:watch",
        status="running",
        progress="running · alive",
        state={"activity": {"entries": [{"kind": "tool", "text": "Bash pytest", "at": None}], "at": 1790000000}},
    )
    assert {s["id"]: s["busy"] for s in client.get("/api/sessions").json()}[root["id"]] is True
    detail = client.get(f"/api/sessions/{root['id']}").json()
    assert [(w["title"], w["status"], w["progress"]) for w in detail["workers"]] == [
        ("Fix footer", "running", "running · alive")
    ]
    assert detail["workers"][0]["session_id"] == root["id"]
    assert detail["workers"][0]["activity"]["at"] == 1790000000
    # An Orca watch with no agent recorded (an older row) says so with empty strings.
    assert detail["workers"][0]["agent"] == {"agent": "", "model": "", "effort": "", "tier": "", "launch_model": ""}

    # Its log: this bot has no Orca plugin to read it from now, so it's what was kept.
    log = client.get(f"/api/sessions/{root['id']}/workers/{worker.pk}/log").json()
    assert (log["live"], log["entries"][0]["text"]) == (False, "Bash pytest")
    assert client.get(f"/api/sessions/{root['id']}/workers/{root['id']}/log").status_code == 404

    # A worker whose next step is long overdue (a restart lost it) is started again.
    started = []
    monkeypatch.setattr(tasks, "queue_worker", lambda worker_id, delay: started.append(worker_id))
    from django.test import override_settings

    with override_settings(DJANGO_ERGO={"WORKER_RUNNER": "ergonaut.apps.bots.tasks.queue_worker"}):
        Worker.objects.filter(pk=worker.pk).update(next_poll_at=timezone.now() - timezone.timedelta(minutes=10))
        assert tasks.resume_workers() == 1
    Worker.objects.filter(pk=worker.pk).update(status="completed")
    assert {s["id"]: s["busy"] for s in client.get("/api/sessions").json()}[root["id"]] is False


@pytest.mark.django_db(transaction=True)
def test_chat_workers_name_their_agent_model_effort_and_tier(client, cook, use_bots):
    from django_ergo.conversation.models import Worker

    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()
    Worker.objects.create(
        session_id=root["id"],
        bot_name="kitchen",
        title="claude: Tooling audit",
        function="agent:orca",
        status="running",
        state={
            "agent": "claude",
            "model": "claude-haiku-5-5",
            "effort": "low",
            "dispatch_receipt": {"requested": {"tier": "small"}, "launch_model": "anthropic/claude-haiku-5-5"},
        },
    )
    Worker.objects.create(session_id=root["id"], bot_name="kitchen", title="Index", function="task:index")
    detail = client.get(f"/api/sessions/{root['id']}").json()
    agents = {w["title"]: w["agent"] for w in detail["workers"]}
    assert agents == {
        "claude: Tooling audit": {
            "agent": "claude",
            "model": "claude-haiku-5-5",
            "effort": "low",
            "tier": "small",
            "launch_model": "anthropic/claude-haiku-5-5",
        },
        "Index": None,  # not a coding agent
    }


@pytest.mark.django_db(transaction=True)
def test_shell_workers_returns_only_active_workers_visible_to_the_user(client, cook, use_bots):
    from django_ergo.conversation.models import Worker

    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()
    Worker.objects.create(
        session_id=root["id"],
        bot_name="kitchen",
        title="Queued shell job",
        function="orca:watch",
        status="queued",
    )
    Worker.objects.create(
        session_id=root["id"],
        bot_name="kitchen",
        title="Finished shell job",
        function="orca:watch",
        status="completed",
    )

    response = client.get("/api/workers")

    assert response.status_code == 200
    assert [(row["title"], row["status"], row["session_id"]) for row in response.json()] == [
        ("Queued shell job", "queued", root["id"])
    ]


@pytest.mark.django_db(transaction=True)
def test_browse_a_bot_tables_rows(client, cook, use_bots, monkeypatch):
    from django_ergo.bots.runtime import Bot
    from django_ergo.conversation.models import BotJob

    use_bots(say("hi"))
    # Any model stands in for a bot table here.
    monkeypatch.setattr(Bot, "table", lambda self, name: BotJob if name.lower() == "botjob" else Bot.__dict__["nope"])
    for i in range(7):
        BotJob.objects.create(
            bot_name="kitchen", name=f"job {i}", target="tools/x.py:pull" if i % 2 else "tools/y.py:push"
        )
    first = client.get("/api/bots/kitchen/tables/BotJob/rows?page_size=3&order=-name").json()
    assert (first["count"], len(first["rows"]), first["page_size"]) == (7, 3, 3)
    assert [r["name"] for r in first["rows"]] == ["job 6", "job 5", "job 4"]
    assert {"name": "name", "type": "CharField"} in first["fields"]
    last = client.get("/api/bots/kitchen/tables/BotJob/rows?page_size=3&page=3&order=name").json()
    assert [r["name"] for r in last["rows"]] == ["job 6"]
    found = client.get("/api/bots/kitchen/tables/BotJob/rows?q=y.py").json()
    assert found["count"] == 4
    assert client.get("/api/bots/kitchen/tables/BotJob/rows?order=no_such_field").status_code == 200
    monkeypatch.setattr(Bot, "table", lambda self, name: (_ for _ in ()).throw(LookupError("kitchen has no table")))
    assert client.get("/api/bots/kitchen/tables/Nope/rows").status_code == 404


@pytest.mark.django_db(transaction=True)
def test_sessions_show_unread_replies_and_what_needs_attention(client, cook, use_bots):
    from django_ergo.conversation.models import ConversationSession

    use_bots(say("You have 4 eggs."), say("Which store?", ["Safeway", "Costco"], kind="question"))
    root = post(client, "/api/bots/kitchen/root").json()

    def listed():
        s = {x["id"]: x for x in client.get("/api/sessions").json()}[root["id"]]
        return s["unread"], s["attention"]

    assert listed() == (False, False)
    post(client, f"/api/sessions/{root['id']}/messages", {"text": "How many eggs?"})
    # A reply the owner hasn't opened yet is unread; opening the chat reads it.
    ConversationSession.objects.filter(id=root["id"]).update(read_at="2000-01-01T00:00Z")
    assert listed() == (True, False)
    client.get(f"/api/sessions/{root['id']}")
    assert listed() == (False, False)

    # A question waits on the user until they answer it.
    post(client, f"/api/sessions/{root['id']}/messages", {"text": "Buy more"})
    client.get(f"/api/sessions/{root['id']}")
    assert listed() == (False, True)


@pytest.mark.django_db(transaction=True)
def test_report_marks_never_opened_thread_unread(client, cook, use_bots):
    from django_ergo.bots import messaging
    from django_ergo.conversation.models import ConversationSession, StructuredCall, ThreadMessage

    use_bots(say("Report received."), say("Another report received."))
    sender = ConversationSession.objects.create(user=cook, bot_name="kitchen", metadata={"bot_role": "root"})
    thread = ConversationSession.objects.create(
        user=cook, bot_name="kitchen", parent=sender, metadata={"bot_role": "thread", "title": "Starter"}
    )
    legacy = ConversationSession.objects.create(
        user=cook, bot_name="kitchen", parent=sender, metadata={"bot_role": "thread", "title": "Old thread"}
    )
    StructuredCall.objects.create(session=legacy, user=cook, kind="chat_reply", status="completed")

    def unread(session):
        return {row["id"]: row["unread"] for row in client.get("/api/sessions").json()}[str(session.id)]

    report = ThreadMessage.objects.create(
        sender_session=sender, recipient_session=thread, text="Done", metadata={"report": True}
    )
    assert not unread(thread)  # queued is not yet delivered
    assert not unread(legacy)  # migration-era null read_at alone does not make old replies unread
    messaging.deliver(str(report.id), registry=webhooks.get_registry())
    assert unread(thread)
    assert not unread(legacy)

    client.get(f"/api/sessions/{thread.id}")
    assert not unread(thread)
    report = ThreadMessage.objects.create(
        sender_session=sender, recipient_session=thread, text="More", metadata={"report": True}
    )
    messaging.deliver(str(report.id), registry=webhooks.get_registry())
    assert unread(thread)


@pytest.mark.django_db(transaction=True)
def test_threads_are_grouped_by_status_with_the_bots_status_line(client, cook, use_bots):
    from django_ergo.conversation.links import GITHUB_PR
    from django_ergo.conversation.models import ConversationAttachment, ConversationSession, StructuredCall

    use_bots(
        say("On it.", status="Checking the pantry"),
        say("Which store?", ["Safeway", "Costco"], kind="question", status="Pick a store"),
    )
    root = post(client, "/api/bots/kitchen/root").json()

    def listed(session_id=root["id"]):
        return {s["id"]: s for s in client.get("/api/sessions").json()}[session_id]

    assert (listed()["bucket"], listed()["status_line"]) == ("idle", "")
    post(client, f"/api/sessions/{root['id']}/messages", {"text": "How many eggs?"})
    assert (listed()["bucket"], listed()["status_line"]) == ("idle", "Checking the pantry")
    post(client, f"/api/sessions/{root['id']}/messages", {"text": "Buy more"})
    s = listed()
    assert (s["bucket"], s["waiting_for"], s["status_line"]) == ("waiting", "question", "Pick a store")

    # A failed turn waits on the user too, and a running one is working.
    StructuredCall.objects.create(kind="chat_reply", session_id=root["id"], user=cook, status="failed")
    assert (listed()["bucket"], listed()["waiting_for"]) == ("waiting", "failure")
    StructuredCall.objects.create(kind="chat_reply", session_id=root["id"], user=cook, status="in_progress")
    assert (listed()["bucket"], listed()["waiting_for"]) == ("working", "")

    # A resolved thread shows its summary; its pull requests come along as chips.
    thread = ConversationSession.objects.create(
        user=cook,
        bot_name="kitchen",
        parent_id=root["id"],
        status="completed",
        metadata={"bot_role": "thread", "title": "Build it", "resolved_summary": "Shipped in PR 40"},
    )
    ConversationAttachment.objects.create(
        session=thread,
        url="https://github.com/acme/app/pull/40",
        metadata={"link": GITHUB_PR, "repo": "acme/app", "number": 40, "state": "merged"},
    )
    # A quiet thread with an open pull request is ready for review.
    review = ConversationSession.objects.create(
        user=cook, bot_name="kitchen", parent_id=root["id"], metadata={"bot_role": "thread", "title": "Fix it"}
    )
    ConversationAttachment.objects.create(
        session=review,
        url="https://github.com/acme/app/pull/41",
        metadata={"link": GITHUB_PR, "repo": "acme/app", "number": 41, "state": "open"},
    )
    assert listed(str(review.id))["bucket"] == "review"

    s = listed(str(thread.id))
    assert (s["bucket"], s["status_line"]) == ("resolved", "Shipped in PR 40")
    assert [(pr["number"], pr["state"]) for pr in s["prs"]] == [(40, "merged")]

    # Pinning doesn't count as activity.
    before = listed(str(thread.id))["updated_at"]
    assert post(client, f"/api/sessions/{thread.id}/pin", {"pinned": True}).json()["pinned"] is True
    assert (listed(str(thread.id))["pinned"], listed(str(thread.id))["updated_at"]) == (True, before)
    assert post(client, f"/api/sessions/{thread.id}/pin", {"pinned": False}).json()["pinned"] is False


@pytest.mark.django_db(transaction=True)
def test_chats_pick_a_model_from_providers(client, cook, use_bots, monkeypatch):
    from django_ergo.bots.providers import Providers

    use_bots(say("hi"))
    webhooks.get_registry().providers = Providers.from_dict(
        {
            "providers": {
                "anthropic": {"type": "claude", "api_key_env": "TEST_CLAUDE_KEY", "models": ["claude-opus-5-5"]},
                "spare": {"type": "claude", "api_key_env": "TEST_UNSET_KEY", "models": ["claude-haiku-4-5"]},
                "openai": {"type": "openai", "models": ["gpt-6-sol"]},
            }
        }
    )
    monkeypatch.setenv("TEST_CLAUDE_KEY", "k")
    monkeypatch.delenv("TEST_UNSET_KEY", raising=False)

    models = client.get("/api/bots/kitchen/models").json()
    assert [(m["id"], m["engine_type"], m["available"]) for m in models["models"]] == [
        ("anthropic/claude-opus-5-5", "claude", True),
        ("spare/claude-haiku-4-5", "claude", False),
        ("openai/gpt-6-sol", "openai", True),
    ]
    root = post(client, "/api/bots/kitchen/root").json()
    assert (root["engine_type"], root["model"]) == ("claude", "")

    picked = post(client, f"/api/sessions/{root['id']}/model", {"model": "anthropic/claude-opus-5-5"})
    assert picked.json()["model"] == "anthropic/claude-opus-5-5"
    assert post(client, f"/api/sessions/{root['id']}/model", {"model": "spare/claude-haiku-4-5"}).status_code == 409
    assert post(client, f"/api/sessions/{root['id']}/model", {"model": "nope/x"}).status_code == 400

    # A model on another engine takes the next turn; the history stays as it is.
    from django_ergo.conversation.models import ConversationSession, MessageBlock, SessionMessage

    session = ConversationSession.objects.get(id=root["id"])
    asked = SessionMessage.objects.create(session=session, role="user", sequence=0)
    MessageBlock.objects.create(message=asked, block_type="text", sequence=0, text="Dinner?")
    moved = post(client, f"/api/sessions/{root['id']}/model", {"model": "openai/gpt-6-sol"}).json()
    assert (moved["engine_type"], moved["model"]) == ("openai", "openai/gpt-6-sol")
    assert [m.content_blocks.get().text for m in session.messages.all()] == ["Dinner?"]

    # Even while a turn runs (it finishes on its model); "" goes back to the bot's default.
    monkeypatch.setattr("ergonaut.apps.bots.tasks.turn_running", lambda session_id: True)
    back = post(client, f"/api/sessions/{root['id']}/model", {"model": ""}).json()
    assert (back["engine_type"], back["model"]) == ("claude", "")


@pytest.mark.django_db(transaction=True)
def test_private_pool_models_are_only_for_allowlisted_bots(client, cook, use_bots, monkeypatch):
    from django_ergo.bots.providers import Providers
    from django_ergo.conversation.models import ConversationSession

    use_bots(say("hi"))
    pool = {
        "enabled": True,
        "provider": "fireworks",
        "allowed_bots": ["personal"],
        "default": "flash",
        "models": {"flash": "accounts/fireworks/models/deepseek-v4p1-flash-1017"},
    }
    registry = webhooks.get_registry()
    registry.providers = Providers.from_dict(
        {"providers": {"openai": {"type": "openai", "models": ["gpt-6-sol"]}}, "private_pools": {"personal": pool}}
    )
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw-test-sentinel")

    # kitchen isn't in allowed_bots: no private model is listed, and picking one is refused.
    models = client.get("/api/bots/kitchen/models").json()
    assert [m["id"] for m in models["models"]] == ["openai/gpt-6-sol"]
    assert models["private_models"] == []
    root = post(client, "/api/bots/kitchen/root").json()
    for selector in ("personal", "personal/flash"):
        refused = post(client, f"/api/sessions/{root['id']}/model", {"model": selector})
        assert refused.status_code == 403
        assert "isn't allowed to use private pool 'personal'" in refused.json()["detail"]
    thread = post(client, "/api/bots/kitchen/threads", {"model": "personal/flash"})
    assert thread.status_code in (403, 409)  # refused (or threads are off for kitchen)
    assert not ConversationSession.objects.filter(model__startswith="personal").exists()

    # Once kitchen is allowlisted, its private members are listed apart and can be picked.
    registry.providers = Providers.from_dict(
        {
            "providers": {"openai": {"type": "openai", "models": ["gpt-6-sol"]}},
            "private_pools": {"personal": {**pool, "allowed_bots": ["kitchen"]}},
        }
    )
    models = client.get("/api/bots/kitchen/models").json()
    # The picker lists exactly what the chat may use: its private models, no public ones.
    assert [m["id"] for m in models["models"]] == ["personal/flash"]
    assert models["privacy"]["restricted"] is True
    assert [(m["id"], m["billing"], m["available"]) for m in models["private_models"]] == [
        ("personal/flash", "api", True)
    ]
    picked = post(client, f"/api/sessions/{root['id']}/model", {"model": "personal/flash"}).json()
    assert (picked["model"], picked["engine_type"]) == ("personal/flash", "fireworks")
    for model in ("openai/gpt-6-sol", "auto/small"):
        refused = post(client, f"/api/sessions/{root['id']}/model", {"model": model})
        assert refused.status_code == 403
    assert ConversationSession.objects.get(pk=root["id"]).model == "personal/flash"


@pytest.mark.django_db(transaction=True)
def test_chats_pick_an_effort_that_reaches_the_engine(client, cook, use_bots):
    from django_ergo.bots.providers import Providers
    from django_ergo.conversation.models import ConversationSession

    use_bots(say("hi"))
    registry = webhooks.get_registry()
    registry.providers = Providers.from_dict({"providers": {"openai": {"type": "openai", "models": ["gpt-6-sol"]}}})
    root = post(client, "/api/bots/kitchen/root").json()
    assert root["effort"] == ""
    post(client, f"/api/sessions/{root['id']}/model", {"model": "openai/gpt-6-sol"})

    picked = post(client, f"/api/sessions/{root['id']}/effort", {"effort": "xhigh"})
    assert picked.json()["effort"] == "xhigh"
    session = ConversationSession.objects.get(id=root["id"])
    assert registry.bots["kitchen"].engine_spec(session).config["reasoning_effort"] == "xhigh"
    assert post(client, f"/api/sessions/{root['id']}/effort", {"effort": "ludicrous"}).status_code == 400

    back = post(client, f"/api/sessions/{root['id']}/effort", {"effort": ""}).json()
    assert back["effort"] == ""
    session.refresh_from_db()
    assert "reasoning_effort" not in registry.bots["kitchen"].engine_spec(session).config


@pytest.mark.django_db(transaction=True)
def test_a_failed_turn_explains_itself_and_can_be_resumed_or_dismissed(client, cook, use_bots, immediate_events):
    from django_ergo.conversation.models import StructuredCall

    use_bots(say("Picked up where I left off."))
    root = post(client, "/api/bots/kitchen/root").json()
    failed = StructuredCall.objects.create(
        kind="chat_reply",
        session_id=root["id"],
        user=cook,
        request="Plan dinner",
        status="failed",
        error="API call failed: Error code: 429 - {'error': {'message': 'You have no credits remaining.'}}",
    )

    def listed():
        return {s["id"]: s for s in client.get("/api/sessions").json()}[root["id"]]["attention"]

    call = client.get(f"/api/sessions/{root['id']}").json()["calls"][-1]
    assert call["error_summary"] == "The model provider's account is out of credits."
    assert call["error_hint"] == "Add credits to the account, then Resume."
    assert listed() is True

    assert post(client, f"/api/calls/{failed.id}/dismiss").json()["dismissed"] is True
    assert listed() is False

    turn = post(client, f"/api/sessions/{root['id']}/resume").json()
    assert turn["text"] == "Picked up where I left off."
    latest = StructuredCall.objects.filter(session_id=root["id"]).latest("created_at")
    assert "out of credits" in latest.request
    assert "An unfinished tool call was not saved" not in latest.request
    from django_ergo.conversation.models import SessionMessage

    incoming = SessionMessage.objects.get(session_id=root["id"], sequence=latest.first_sequence)
    assert incoming.author == {"kind": "system", "ref": "ergo", "display_name": "Ergo"}
    assert incoming.provenance["kind"] == "event"
    rendered = client.get(f"/api/sessions/{root['id']}").json()["messages"][0]
    assert rendered["author"] == incoming.author
    assert rendered["provenance"]["kind"] == "event"
    assert post(client, f"/api/sessions/{root['id']}/resume").status_code == 409  # it didn't fail this time


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("error", "summary"),
    [
        (
            "Model hit its max_tokens limit before finishing; raise StructuredCallSpec.max_tokens",
            "The response was cut off at the output limit.",
        ),
        (
            "The model's response was cut off because it reached the max_tokens output limit (512 tokens).",
            "The response was cut off at the output limit (512 tokens).",
        ),
        (
            "Model hit its max_tokens limit (4096 output tokens) before finishing",
            "The response was cut off at the output limit (4096 tokens).",
        ),
    ],
)
def test_output_limit_resume_is_explicit_and_can_be_repeated(client, cook, use_bots, immediate_events, error, summary):
    from django_ergo.conversation.models import StructuredCall

    use_bots(say("A shorter answer."), say("A shorter answer."))
    root = post(client, "/api/bots/kitchen/root").json()
    url = f"/api/sessions/{root['id']}"

    for _ in range(2):
        failed = StructuredCall.objects.create(
            kind="chat_reply", session_id=root["id"], user=cook, request="Tell a story", status="failed", error=error
        )
        detail = client.get(url).json()
        call = next(call for call in detail["calls"] if call["id"] == str(failed.id))
        assert call["error_summary"] == summary
        assert "Resume" in call["error_hint"]
        assert StructuredCall.objects.filter(session_id=root["id"]).latest("created_at").id == failed.id

        assert post(client, f"{url}/resume").json()["text"] == "A shorter answer."
        failed.refresh_from_db()
        assert failed.metadata["resumed"] is True
        resumed = StructuredCall.objects.filter(session_id=root["id"]).latest("created_at")
        assert summary.rstrip(".") in resumed.request
        assert "An unfinished tool call was not saved or run" in resumed.request
        assert "one file per call" in resumed.request
        assert "2,000 words" in resumed.request


@pytest.mark.django_db(transaction=True)
def test_a_long_chat_comes_a_page_at_a_time(client, cook, use_bots):
    from django_ergo.conversation.models import ConversationSession, MessageBlock, SessionMessage, StructuredCall

    use_bots(say("hi"))
    session = ConversationSession.objects.create(
        user=cook, bot_name="kitchen", engine_type="openai", metadata={"bot_role": "root"}
    )
    for n in range(120):
        message = SessionMessage.objects.create(session=session, role="user" if n % 2 == 0 else "assistant", sequence=n)
        MessageBlock.objects.create(message=message, block_type="text", sequence=0, text=f"m{n}")
    old = StructuredCall.objects.create(
        kind="chat_reply", session=session, status="completed", first_sequence=0, last_sequence=1
    )
    span = StructuredCall.objects.create(
        kind="chat_reply", session=session, status="completed", first_sequence=60, last_sequence=75
    )
    new = StructuredCall.objects.create(
        kind="chat_reply", session=session, status="completed", first_sequence=118, last_sequence=119
    )

    page = client.get(f"/api/sessions/{session.id}").json()
    assert [m["line"] for m in page["messages"]] == list(range(70, 120))
    assert (page["first_line"], page["has_more"], page["message_count"]) == (70, True, 120)
    assert {c["id"] for c in page["calls"]} == {str(span.id), str(new.id)}

    older = client.get(f"/api/sessions/{session.id}?before=70").json()
    assert [m["line"] for m in older["messages"]] == list(range(20, 70))
    assert (older["first_line"], older["has_more"]) == (20, True)
    assert {c["id"] for c in older["calls"]} == {str(span.id)}

    oldest = client.get(f"/api/sessions/{session.id}?before=20").json()
    assert [m["line"] for m in oldest["messages"]] == list(range(20))
    assert (oldest["first_line"], oldest["has_more"]) == (0, False)
    assert {c["id"] for c in oldest["calls"]} == {str(old.id)}

    # A message link (#m-30) asks for the page around its line; near the end that's the newest page.
    around = client.get(f"/api/sessions/{session.id}?around=30&limit=10").json()
    assert [m["line"] for m in around["messages"]] == list(range(26, 36))
    assert (around["first_line"], around["has_more"]) == (26, True)
    newest = client.get(f"/api/sessions/{session.id}?around=115&limit=10").json()
    assert [m["line"] for m in newest["messages"]] == list(range(110, 120))


@pytest.mark.django_db(transaction=True)
def test_thread_cards_and_pull_requests(client, cook, use_bots):
    from django_ergo.conversation.links import record_pull_requests
    from django_ergo.conversation.models import ConversationSession, ThreadMessage

    use_bots(say("Opened https://github.com/boundcorp/ergo-bots/pull/40 for it."))
    root = post(client, "/api/bots/kitchen/root").json()
    sender = ConversationSession.objects.get(id=root["id"])
    thread = ConversationSession.objects.create(
        user=cook, bot_name="kitchen", parent=sender, metadata={"bot_role": "thread", "title": "Build it"}
    )
    message = ThreadMessage.objects.create(
        sender_session=sender, recipient_session=thread, text="Please build it", status="delivered"
    )
    record_pull_requests(thread, "https://github.com/boundcorp/django-ergo/pull/7")

    [card] = client.get(f"/api/sessions/{root['id']}").json()["sent"]
    assert (card["message_id"], card["status"], card["text"]) == (str(message.id), "working", "Please build it")
    assert (card["thread"]["id"], card["thread"]["title"], card["thread"]["state"]) == (
        str(thread.id),
        "Build it",
        "idle",
    )
    assert [(p["repo"], p["number"]) for p in card["prs"]] == [("boundcorp/django-ergo", 7)]

    message.status, message.reply_text = "answered", "Done: https://github.com/boundcorp/ergo-bots/pull/41"
    message.save()
    [card] = client.get(f"/api/sessions/{root['id']}").json()["sent"]
    assert card["status"] == "done"
    assert [p["number"] for p in card["prs"]] == [7, 41]

    # A reply that links a pull request records it in the chat, as a file with a link.
    post(client, f"/api/sessions/{root['id']}/messages", {"text": "Ship it"})
    detail = client.get(f"/api/sessions/{root['id']}").json()
    assert [(p["number"], p["state"]) for p in detail["prs"]] == [(40, "")]
    [file] = [f for f in client.get(f"/api/sessions/{root['id']}/attachments").json() if f["link"]]
    assert (file["filename"], file["view"], file["link"]["number"]) == ("ergo-bots#40", "", 40)


@pytest.mark.django_db(transaction=True)
def test_a_resolved_thread_shows_who_resolved_it_and_why(client, cook, use_bots):
    from django_ergo.conversation.models import ConversationSession, ThreadMessage

    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()
    sender = ConversationSession.objects.get(id=root["id"])
    thread = ConversationSession.objects.create(
        user=cook,
        bot_name="kitchen",
        parent=sender,
        status="completed",
        metadata={
            "bot_role": "thread",
            "title": "Build it",
            "resolved_by": "kitchen · Main",
            "resolved_summary": "Shipped in PR 40",
        },
    )
    ThreadMessage.objects.create(sender_session=sender, recipient_session=thread, text="Build it", status="answered")

    detail = client.get(f"/api/sessions/{thread.id}").json()["session"]
    assert (detail["resolved_by"], detail["resolved_summary"]) == ("kitchen · Main", "Shipped in PR 40")
    [card] = client.get(f"/api/sessions/{root['id']}").json()["sent"]
    assert (card["thread"]["archived"], card["thread"]["resolved_summary"]) == (True, "Shipped in PR 40")

    # Reopened, it isn't resolved any more (even if the metadata lingers).
    thread.status = "active"
    thread.save()
    assert client.get(f"/api/sessions/{thread.id}").json()["session"]["resolved_summary"] == ""


@pytest.mark.django_db(transaction=True)
def test_context_snapshot_compactions_and_visibility(client, cook, use_bots):
    from django_ergo.conversation.models import ConversationCompaction, ConversationSession, StructuredCall

    use_bots(say("first"), say("second"))
    session_id = post(client, "/api/bots/kitchen/root").json()["id"]
    first = post(client, f"/api/sessions/{session_id}/messages", {"text": "hello"}).json()
    assert first["context"]["context_window"] == 200000
    assert all("text" not in section for section in first["context"]["sections"])
    context = client.get(f"/api/calls/{first['call_id']}/context").json()
    assert context["context_window"] == 200000
    assert context["compact_at_tokens"] == 150000
    assert context["compaction"] is None
    assert context["native_messages"]["first_sequence"] == 0
    assert context["sections"][0]["title"] == "This chat"
    assert context["sections"][0]["text"]
    assert (context["request_tokens"], context["requests"]) == (context["prompt_tokens"], 1)
    session = ConversationSession.objects.get(pk=session_id)
    compaction = ConversationCompaction.objects.create(
        session=session,
        mode="context_size",
        from_sequence=0,
        upto_sequence=session.messages.latest("sequence").sequence,
        message_count=session.messages.count(),
        reason="test",
        summary="User said hello; first reply sent",
    )
    second = post(client, f"/api/sessions/{session_id}/messages", {"text": "continue"}).json()
    context = client.get(f"/api/calls/{second['call_id']}/context").json()
    assert context["compaction"]["summary"] == compaction.summary
    assert context["compaction"]["id"] == str(compaction.pk)
    payload = client.get(f"/api/sessions/{session_id}").json()
    assert payload["compactions"] == [
        {
            "id": str(compaction.pk),
            "upto_sequence": compaction.upto_sequence,
            "from_sequence": 0,
            "message_count": compaction.message_count,
            "reason": "test",
            "created_at": compaction.created_at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        }
    ]
    latest = next(c for c in payload["calls"] if c["id"] == second["call_id"])
    assert all("text" not in s for s in latest["context"]["sections"])
    assert latest["context"]["section_tokens"] > 0
    assert client.get(f"/api/sessions/{session_id}/compactions/{compaction.pk}").json() == {
        "summary": compaction.summary
    }
    old = StructuredCall.objects.create(user=cook, kind="old", session=session)
    assert client.get(f"/api/calls/{old.pk}/context").json() is None
    other = get_user_model().objects.create_user("other-context", password="pw")
    client.force_login(other)
    assert client.get(f"/api/calls/{second['call_id']}/context").status_code == 404
    assert client.get(f"/api/sessions/{session_id}/compactions/{compaction.pk}").status_code == 404
    other.is_superuser = True
    other.save()
    assert client.get(f"/api/calls/{second['call_id']}/context").status_code == 200


@pytest.mark.django_db(transaction=True)
def test_delegated_context_endpoints_and_context_out(client, cook, use_bots):
    from types import SimpleNamespace

    from django_ergo.bots.skillset import SkillDef, SkillSet
    from django_ergo.conversation.delegate import _delegate_context
    from django_ergo.conversation.models import ConversationSession, StructuredCall

    from ergonaut.api.bots import context_out

    use_bots(say("hi"))
    session_id = post(client, "/api/bots/kitchen/root").json()["id"]
    session = ConversationSession.objects.get(pk=session_id)
    kit = SkillSet(None, [SkillDef("history", ""), SkillDef("pantry", "")], state={"pantry": 0})
    run = SimpleNamespace(
        toolkits=[kit],
        tool_schemas=[{}, {}, {}],
        transcript=SimpleNamespace(
            sections=[
                {"title": "This chat", "tokens": 12, "text": "SUPER_SECRET_PROMPT_TEXT", "complete": True},
                {"title": "Skills", "tokens": 8, "text": "SUPER_SECRET_SKILLS_TEXT", "complete": True},
            ]
        ),
    )
    delegated_ctx = _delegate_context(
        run,
        "SUPER_SECRET_USER_PROMPT",
        "SUPER_SECRET_RULES",
        {"largest_request_tokens": 420},
        num_turns=2,
    )
    call = StructuredCall.objects.create(
        user=cook,
        session=session,
        kind="chat_reply",
        engine_type="antigravity",
        input_tokens=500,
        cache_read_input_tokens=100,
        metadata={"context": delegated_ctx},
    )

    out = context_out(call)
    assert out is not None
    assert out["section_tokens"] == 20
    assert isinstance(out["section_tokens"], int)
    assert out["section_tokens_by_title"] == {"This chat": 12, "Skills": 8}
    assert out["tool_count"] == 3
    assert out["active_skills"] == ["history", "pantry"]
    assert out["prompt_chars"] == len("SUPER_SECRET_USER_PROMPT") + len("SUPER_SECRET_RULES")
    assert out["prompt_tokens"] == 600
    assert out["request_tokens"] == 420
    assert out["requests"] == 2
    assert all("text" not in s for s in out["sections"])
    assert "SUPER_SECRET" not in json.dumps(out)

    session_payload = client.get(f"/api/sessions/{session_id}").json()
    session_call = next(c for c in session_payload["calls"] if c["id"] == str(call.pk))
    assert session_call["context"]["section_tokens"] == 20
    assert session_call["context"]["section_tokens_by_title"] == {"This chat": 12, "Skills": 8}
    assert "SUPER_SECRET" not in json.dumps(session_call["context"])

    ctx_resp = client.get(f"/api/calls/{call.pk}/context").json()
    assert ctx_resp["section_tokens"] == 20
    assert ctx_resp["section_tokens_by_title"] == {"This chat": 12, "Skills": 8}
    assert ctx_resp["tool_count"] == 3
    assert ctx_resp["active_skills"] == ["history", "pantry"]
    assert ctx_resp["prompt_chars"] == out["prompt_chars"]
    assert ctx_resp["prompt_tokens"] == 600
    assert ctx_resp["request_tokens"] == 420
    assert ctx_resp["requests"] == 2
    assert [s["title"] for s in ctx_resp["sections"]] == ["This chat", "Skills"]
    assert all("text" not in s for s in ctx_resp["sections"])
    assert "SUPER_SECRET" not in json.dumps(ctx_resp)


@pytest.mark.django_db(transaction=True)
def test_malformed_context_metadata_is_normalized_in_context_endpoints(client, cook, use_bots):
    from django_ergo.conversation.models import ConversationSession, StructuredCall

    from ergonaut.api.bots import context_out

    use_bots(say("hi"))
    session_id = post(client, "/api/bots/kitchen/root").json()["id"]
    session = ConversationSession.objects.get(pk=session_id)

    non_dict_ctx = StructuredCall.objects.create(
        user=cook,
        session=session,
        kind="chat_reply",
        metadata={"context": "bad-string"},
    )
    assert context_out(non_dict_ctx) is None
    resp = client.get(f"/api/calls/{non_dict_ctx.pk}/context")
    assert resp.status_code == 200
    assert resp.json() is None

    bad_sections_int = StructuredCall.objects.create(
        user=cook,
        session=session,
        kind="chat_reply",
        metadata={"context": {"sections": 42, "section_tokens": {"Skills": 7, "Bool": True, "Str": "5"}}},
    )
    out_int = context_out(bad_sections_int)
    assert out_int["sections"] == []
    assert out_int["section_tokens"] == 7
    assert out_int["section_tokens_by_title"] == {"Skills": 7}
    resp_int = client.get(f"/api/calls/{bad_sections_int.pk}/context")
    assert resp_int.status_code == 200
    assert resp_int.json()["sections"] == []
    assert resp_int.json()["section_tokens"] == 7

    bad_sections_str = StructuredCall.objects.create(
        user=cook,
        session=session,
        kind="chat_reply",
        metadata={
            "context": {
                "sections": "oops",
                "compaction": "not-a-dict",
                "active_skills": "not-a-list",
            }
        },
    )
    out_str = context_out(bad_sections_str)
    assert out_str["sections"] == []
    assert out_str["section_tokens"] == 0
    assert out_str["compaction"] is None
    assert "active_skills" not in out_str
    resp_str = client.get(f"/api/calls/{bad_sections_str.pk}/context")
    assert resp_str.status_code == 200
    assert resp_str.json()["sections"] == []
    assert resp_str.json()["compaction"] is None

    mixed_sections = StructuredCall.objects.create(
        user=cook,
        session=session,
        kind="chat_reply",
        input_tokens=10,
        metadata={
            "context": {
                "sections": [
                    "non-dict-entry",
                    42,
                    {"title": "Valid", "tokens": 11, "complete": False, "text": "body-text"},
                    {"title": 999, "tokens": None, "text": 123},
                    {"tokens": True},
                    {"title": "BadTokens", "tokens": "99", "complete": None},
                ],
                "active_skills": ["history", 123, None, "pantry"],
                "compaction": {"id": "not-a-uuid", "upto_sequence": 3},
                "prompt_chars": True,
            }
        },
    )
    out_mixed = context_out(mixed_sections)
    assert out_mixed["sections"] == [
        {"title": "Valid", "tokens": 11, "complete": False},
        {"title": "", "tokens": 0, "complete": True},
        {"title": "", "tokens": 0, "complete": True},
        {"title": "BadTokens", "tokens": 0, "complete": True},
    ]
    assert out_mixed["section_tokens"] == 11
    assert out_mixed["active_skills"] == ["history", "pantry"]
    assert "prompt_chars" not in out_mixed

    session_payload = client.get(f"/api/sessions/{session_id}").json()
    for call_id in (non_dict_ctx.pk, bad_sections_int.pk, bad_sections_str.pk, mixed_sections.pk):
        assert any(c["id"] == str(call_id) for c in session_payload["calls"])
    mixed_session_call = next(c for c in session_payload["calls"] if c["id"] == str(mixed_sections.pk))
    assert mixed_session_call["context"]["sections"] == out_mixed["sections"]

    resp_mixed = client.get(f"/api/calls/{mixed_sections.pk}/context")
    assert resp_mixed.status_code == 200
    mixed_json = resp_mixed.json()
    assert mixed_json["sections"] == [
        {"title": "Valid", "tokens": 11, "complete": False, "text": "body-text"},
        {"title": "", "tokens": 0, "complete": True},
        {"title": "", "tokens": 0, "complete": True},
        {"title": "BadTokens", "tokens": 0, "complete": True},
    ]
    assert mixed_json["section_tokens"] == 11
    assert mixed_json["active_skills"] == ["history", "pantry"]
    assert mixed_json["compaction"] == {
        "id": "not-a-uuid",
        "upto_sequence": 3,
        "message_count": None,
        "reason": "",
        "created_at": "",
        "summary": "",
    }


@pytest.mark.django_db(transaction=True)
def test_malformed_nested_context_is_safe_in_context_endpoints(client, cook, use_bots):
    from django_ergo.conversation.models import ConversationSession, StructuredCall

    use_bots(say("hi"))
    session_id = post(client, "/api/bots/kitchen/root").json()["id"]
    call = StructuredCall.objects.create(
        user=cook,
        session=ConversationSession.objects.get(pk=session_id),
        kind="chat_reply",
        metadata={
            "context": {
                "compaction": {
                    "reason": {},
                    "upto_sequence": {},
                    "message_count": True,
                    "created_at": [],
                    "id": {},
                    "summary": {},
                },
                "native_messages": {"count": {}, "first_sequence": []},
                "context_window": {},
                "estimated_tokens": True,
                "compact_at_tokens": [],
                "stubbed_results": "2",
            }
        },
    )
    session = client.get(f"/api/sessions/{session_id}").json()
    session_context = next(c["context"] for c in session["calls"] if c["id"] == str(call.pk))
    detail = client.get(f"/api/calls/{call.pk}").json()["context"]
    response = client.get(f"/api/calls/{call.pk}/context")
    assert response.status_code == 200
    for context in (session_context, detail, response.json()):
        assert context["native_messages"] is None
        assert context["compaction"] == {
            "id": None,
            "upto_sequence": None,
            "message_count": None,
            "reason": "",
            "created_at": "",
            "summary": "",
        }
        assert all(
            context[key] is None
            for key in ("context_window", "estimated_tokens", "compact_at_tokens", "stubbed_results")
        )


@pytest.mark.django_db(transaction=True)
def test_routing_page_shows_tiers_and_admins_set_the_priorities(client, cook, use_bots, monkeypatch):
    from django_ergo.bots.providers import Providers
    from django_ergo.conversation.models import RoutingText

    use_bots(say("hi"))
    webhooks.get_registry().providers = Providers.from_dict(
        {
            "providers": {
                "openai": {"type": "openai", "models": ["gpt-6-sol", "gpt-6-luna"]},
            },
            "tiers": {"small": ["openai/gpt-6-luna"], "medium": ["openai/gpt-6-sol"]},
        }
    )
    compiles = []
    monkeypatch.setattr(
        "django_ergo.bots.routing.ensure_compiled", lambda providers, make_engine, retry=False: compiles.append(retry)
    )

    page = client.get("/api/routing").json()
    assert [(t["name"], t["picked"]) for t in page["tiers"]] == [
        ("small", "openai/gpt-6-luna"),
        ("medium", "openai/gpt-6-sol"),
    ]
    assert page["providers"][0]["status"] == "in_use"
    assert (page["text"], page["editable"]) == ("", False)

    text = {"text": "Lean on Claude until its 5-hour window is 85% used."}
    assert client.put("/api/routing", json.dumps(text), content_type="application/json").status_code == 403

    cook.is_superuser = True
    cook.save()
    saved = client.put("/api/routing", json.dumps(text), content_type="application/json").json()
    assert (saved["text"], saved["text_source"], saved["editable"]) == (text["text"], "page", True)
    assert RoutingText.objects.get().updated_by == cook
    assert compiles == [True]

    reset = client.delete("/api/routing").json()
    assert (reset["text"], reset["text_source"]) == ("", "")
    assert not RoutingText.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_routing_refresh_fetches_limits_and_the_page_reports_them_or_the_failure(client, cook, use_bots, monkeypatch):
    from django_ergo.bots.providers import Providers

    use_bots(say("hi"))
    webhooks.get_registry().providers = Providers.from_dict(
        {
            "providers": {"claude": {"type": "claude", "transport": "cli", "models": ["claude-opus-5-5"]}},
            "tiers": {"medium": ["claude/claude-opus-5-5"]},
        }
    )
    assert client.get("/api/routing").json()["capacity"]["sync"]["state"] == "empty"

    resets = int(time.time()) + 3600  # a window that resets in the future
    window = {"id": "5h", "resetsAt": resets * 1000}
    limits = [
        {"id": "anthropic:5h", "label": "Claude 5 Hour", "window": window, "amount": {"unit": "percent", "used": 7}}
    ]
    monkeypatch.setattr(
        "django_ergo.bots.usage_sync.fetch_report",
        lambda: {"reports": [{"provider": "anthropic", "limits": limits}]},
    )
    capacity = client.post("/api/routing/refresh").json()["capacity"]
    assert capacity["sync"]["state"] == "healthy" and capacity["sync"]["succeeded_at"]
    claude = capacity["accounts"][0]
    assert (claude["id"], claude["providers"]) == ("anthropic", ["claude"])
    assert [(w["key"], w["used"], w["resets_at"]) for w in claude["windows"]] == [("five_hour", 7, resets)]

    def fail():
        raise RuntimeError("omp is down")

    monkeypatch.setattr("django_ergo.bots.usage_sync.fetch_report", fail)
    page = client.post("/api/routing/refresh").json()
    assert page["capacity"]["sync"]["state"] == "failed"
    assert "omp is down" in page["capacity"]["sync"]["error"]
    assert page["capacity"]["accounts"][0]["windows"][0]["used"] == 7  # the last known value stays, as stale data


@pytest.mark.django_db(transaction=True)
def test_a_turn_refused_at_its_limit_offers_a_retry_on_another_model(
    client, cook, use_bots, monkeypatch, immediate_events
):
    from django_ergo.bots.providers import Providers
    from django_ergo.conversation.models import ConversationSession, StructuredCall

    use_bots(say("Back on it."))
    webhooks.get_registry().providers = Providers.from_dict(
        {
            "providers": {
                "anthropic": {"type": "claude", "models": ["claude-opus-5-5"]},
                "openai": {"type": "openai", "models": ["gpt-6-sol"]},
            },
            "tiers": {"medium": ["anthropic/claude-opus-5-5", "openai/gpt-6-sol"]},
        }
    )
    root = post(client, "/api/bots/kitchen/root").json()
    assert post(client, f"/api/sessions/{root['id']}/model", {"model": "auto/medium"}).status_code == 200
    session = ConversationSession.objects.get(id=root["id"])
    session.metadata = {**session.metadata, "routed_model": "anthropic/claude-opus-5-5"}
    session.save()
    failed = StructuredCall.objects.create(
        kind="chat_reply",
        session_id=root["id"],
        user=cook,
        request="Plan dinner",
        status="failed",
        error="Claude Code failed: Claude AI usage limit reached|1791200000",
    )

    detail = client.get(f"/api/sessions/{root['id']}").json()
    assert detail["retry_model"] == "openai/gpt-6-sol"
    session.refresh_from_db()
    assert session.metadata["routed_model"] == "anthropic/claude-opus-5-5"  # nothing moved on its own

    assert post(client, f"/api/sessions/{root['id']}/resume?model=nope/x").status_code == 400
    turn = post(client, f"/api/sessions/{root['id']}/resume?model=openai/gpt-6-sol").json()
    assert turn["text"] == "Back on it."
    session.refresh_from_db()
    assert session.metadata["routed_model"] == "openai/gpt-6-sol"
    failed.refresh_from_db()
    assert failed.metadata["resumed"] is True
    assert client.get(f"/api/sessions/{root['id']}").json()["retry_model"] == ""


@pytest.mark.django_db(transaction=True)
def test_session_messages_expose_identity_without_model_attribution(client, cook):
    from django_ergo.conversation.models import ConversationSession

    session = ConversationSession.objects.create(user=cook, bot_name="kitchen", engine_type="claude")
    author = {"kind": "telegram_user", "ref": "123", "display_name": "Actual author"}
    provenance = {
        "kind": "forwarded",
        "forwarded_by": {"kind": "django_user", "ref": str(cook.pk), "display_name": "cook"},
        "origin": {"session_id": "source-chat", "label": "Source chat", "timestamp": "2026-10-05T10:30:00Z"},
        "note": "Separate forwarding note",
        "attachments": [{"id": "shared-file", "filename": "report.pdf", "media_type": "application/pdf"}],
    }
    message = session.messages.create(role="user", sequence=0, author=author, provenance=provenance)
    message.content_blocks.create(block_type="text", text="**Original body**", sequence=0)
    legacy = session.messages.create(role="user", sequence=1)
    legacy.content_blocks.create(block_type="text", text="Legacy body", sequence=0)

    response = client.get(f"/api/sessions/{session.id}")
    assert response.status_code == 200
    forwarded, ordinary = response.json()["messages"]
    assert forwarded["author"] == author
    assert forwarded["provenance"] == provenance
    assert forwarded["blocks"] == [{"type": "text", "text": "**Original body**"}]
    assert ordinary["author"] == {}
    assert ordinary["provenance"] == {}
    assert ordinary["blocks"] == [{"type": "text", "text": "Legacy body"}]


@pytest.mark.django_db(transaction=True)
def test_author_avatar(client, cook):
    from django_ergo.conversation.models import AuthorProfile

    AuthorProfile.objects.create(kind="telegram_user", ref="222", avatar=b"jpeg bytes", avatar_type="image/jpeg")
    AuthorProfile.objects.create(kind="telegram_user", ref="333")

    response = client.get("/api/authors/telegram_user/222/avatar")
    assert response.status_code == 200
    assert response["Content-Type"] == "image/jpeg"
    assert response.content == b"jpeg bytes"
    assert client.get("/api/authors/telegram_user/333/avatar").status_code == 404
    assert client.get("/api/authors/telegram_user/444/avatar").status_code == 404


@pytest.fixture
def search_bots(monkeypatch):
    from types import SimpleNamespace

    from ergonaut.api import bots

    registry = [
        SimpleNamespace(name="kitchen", definition=SimpleNamespace(allowed_users=[])),
        SimpleNamespace(name="helper", definition=SimpleNamespace(allowed_users=[])),
        SimpleNamespace(name="restricted", definition=SimpleNamespace(allowed_users=["other"])),
    ]
    monkeypatch.setattr(bots, "registry", lambda: registry)


@pytest.mark.django_db
def test_session_search_titles_content_permissions_and_anchors(client, cook, search_bots):
    from django_ergo.conversation.models import ConversationSession

    other = get_user_model().objects.create_user("other")
    admin = get_user_model().objects.create_superuser("admin", "admin@example.com", "pw")
    title = ConversationSession.objects.create(
        user=cook,
        bot_name="kitchen",
        engine_type="claude",
        user_title="Needle title",
        metadata={"title": "stale secret"},
    )
    content = ConversationSession.objects.create(
        user=cook,
        bot_name="helper",
        engine_type="claude",
        status="completed",
        metadata={"title": "Finished"},
    )
    message = content.messages.create(role="assistant", sequence=7)
    message.content_blocks.create(block_type="text", sequence=0, text="a" * 100 + " Needle <b>plain</b> " + "z" * 300)
    message.content_blocks.create(block_type="thinking", sequence=1, text="hidden reasoning")
    ConversationSession.objects.create(
        user=other,
        bot_name="kitchen",
        engine_type="claude",
        user_title="Needle private",
    )
    ConversationSession.objects.create(user=cook, bot_name="", engine_type="claude", user_title="Needle no bot")
    ConversationSession.objects.create(
        user=cook,
        bot_name="restricted",
        engine_type="claude",
        user_title="Needle restricted",
    )
    ConversationSession.objects.create(user=cook, bot_name="missing", engine_type="claude", user_title="Needle missing")
    admin_session = ConversationSession.objects.create(
        user=admin,
        bot_name="restricted",
        engine_type="claude",
        user_title="Needle admin",
    )

    response = client.get("/api/bots/session-search", {"q": "  NeEdLe  "})
    assert response.status_code == 200
    results = response.json()
    assert [row["id"] for row in results] == [str(title.id), str(content.id)]
    assert results[0]["title"] == "Needle title"
    assert results[0]["line"] is None and results[0]["snippet"] == ""
    assert results[1]["bot"] == "helper" and results[1]["resolved"] is True
    assert results[1]["line"] == 7
    assert "Needle <b>plain</b>" in results[1]["snippet"]
    assert len(results[1]["snippet"]) <= 180
    assert results[1]["last_activity"]
    assert client.get("/api/bots/session-search", {"q": "stale secret"}).json() == []
    assert client.get("/api/bots/session-search", {"q": "hidden reasoning"}).json() == []
    assert client.get("/api/bots/session-search", {"q": "  "}).json() == []
    assert client.get("/api/bots/session-search", {"q": "x" * 201}).status_code == 400

    client.force_login(admin)
    assert [row["id"] for row in client.get("/api/bots/session-search", {"q": "needle"}).json()] == [
        str(admin_session.id)
    ]
    client.logout()
    assert client.get("/api/bots/session-search", {"q": "needle"}).status_code == 401


@pytest.mark.django_db
def test_session_search_bounds_and_query_count(client, cook, search_bots):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from django_ergo.conversation.models import ConversationSession

    def create_session(n):
        session = ConversationSession.objects.create(
            user=cook, bot_name="kitchen", engine_type="claude", metadata={"title": f"Chat {n}"}
        )
        message = session.messages.create(role="user", sequence=0)
        message.content_blocks.create(block_type="text", sequence=0, text="findme")

    create_session(0)
    with CaptureQueriesContext(connection) as first:
        assert len(client.get("/api/bots/session-search", {"q": "findme"}).json()) == 1
    for n in range(1, 55):
        create_session(n)
    with CaptureQueriesContext(connection) as many:
        rows = client.get("/api/bots/session-search", {"q": "findme"}).json()
    assert len(rows) == 50
    assert len(many) == len(first)


@pytest.mark.django_db
def test_session_search_effective_titles_and_recency(client, cook, search_bots):
    from datetime import timedelta

    from django_ergo.conversation.models import ConversationSession

    older = ConversationSession.objects.create(
        user=cook,
        bot_name="kitchen",
        engine_type="claude",
        metadata={"title": "Project"},
    )
    newer = ConversationSession.objects.create(
        user=cook,
        bot_name="kitchen",
        engine_type="claude",
        user_title="Project renamed",
        metadata={"title": "Project old"},
    )
    main = ConversationSession.objects.create(
        user=cook,
        bot_name="kitchen",
        engine_type="claude",
        metadata={"bot_role": "main"},
    )
    ConversationSession.objects.filter(pk=older.pk).update(updated_at=timezone.now() - timedelta(days=1))
    assert [row["id"] for row in client.get("/api/bots/session-search", {"q": "project"}).json()] == [
        str(newer.id),
        str(older.id),
    ]
    assert client.get("/api/bots/session-search", {"q": "project old"}).json() == []
    assert [row["id"] for row in client.get("/api/bots/session-search", {"q": "main"}).json()] == [str(main.id)]


@pytest.mark.django_db
def test_session_search_only_recent_content_but_all_titles(client, cook, search_bots):
    from django_ergo.conversation.models import ConversationSession, SessionMessage

    old = ConversationSession.objects.create(
        user=cook,
        bot_name="kitchen",
        engine_type="claude",
        user_title="Old title needle",
    )
    old_message = old.messages.create(role="user", sequence=0)
    old_message.content_blocks.create(block_type="text", sequence=0, text="old content needle")
    ConversationSession.objects.bulk_create(
        [ConversationSession(user=cook, bot_name="kitchen", engine_type="claude") for _ in range(499)]
    )
    recent = ConversationSession.objects.create(user=cook, bot_name="kitchen", engine_type="claude")
    messages = SessionMessage.objects.bulk_create(
        [SessionMessage(session=recent, role="user", sequence=n) for n in range(101)]
    )
    messages[0].content_blocks.create(block_type="text", sequence=0, text="outside window needle")
    messages[1].content_blocks.create(block_type="text", sequence=0, text="inside window needle")

    assert client.get("/api/bots/session-search", {"q": "old content needle"}).json() == []
    assert client.get("/api/bots/session-search", {"q": "outside window needle"}).json() == []
    results = client.get("/api/bots/session-search", {"q": "inside window needle"}).json()
    assert [row["id"] for row in results] == [str(recent.id)]
    assert results[0]["line"] == 1
    assert [row["id"] for row in client.get("/api/bots/session-search", {"q": "Old title needle"}).json()] == [
        str(old.id)
    ]


@pytest.mark.django_db(transaction=True)
def test_permanence_toggle_and_close_permissions(client, cook, bot_folder, use_bots):
    (bot_folder / "bot.yaml").write_text(textwrap.dedent(BOT).replace("orchestration: false", "orchestration: true"))
    use_bots(say("hello"))
    thread = post(client, "/api/bots/kitchen/threads", {"title": "Task"}).json()
    url = f"/api/sessions/{thread['id']}"
    assert not thread["is_permanent"]
    assert post(client, f"{url}/permanent", {"is_permanent": True}).json()["is_permanent"]
    from django.test import Client

    from ergonaut.apps.users.models import ApiKey

    _, bot_key = ApiKey.issue(cook, "tool")
    bot_client = Client()
    bot_response = bot_client.post(
        f"{url}/permanent",
        json.dumps({"is_permanent": False}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {bot_key}",
    )
    assert bot_response.status_code == 403
    refused = post(client, f"{url}/close")
    assert refused.status_code == 409 and "permanent" in refused.json()["detail"]
    other = get_user_model().objects.create_user("other-permanence", password="pw")
    client.force_login(other)
    assert post(client, f"{url}/permanent", {"is_permanent": False}).status_code == 403
    client.force_login(cook)
    assert not post(client, f"{url}/permanent", {"is_permanent": False}).json()["is_permanent"]
    from django_ergo.bots.registry import BotRegistry
    from django_ergo.conversation.models import ConversationSession

    bot = webhooks.get_registry().get("kitchen")
    bot.definition.permanent_chats = [thread["id"]]
    BotRegistry().add(bot)
    assert not ConversationSession.objects.get(pk=thread["id"]).is_permanent
    assert post(client, f"{url}/close").json()["status"] == "completed"
    main = post(client, "/api/bots/kitchen/root").json()
    main_url = f"/api/sessions/{main['id']}"
    assert post(client, f"{main_url}/close").status_code == 409
    assert not post(client, f"{main_url}/permanent", {"is_permanent": False}).json()["is_permanent"]
    assert post(client, f"{main_url}/close").json()["status"] == "completed"


@pytest.mark.django_db(transaction=True)
def test_record_report_marks_chat_unread_without_turn(client, cook, use_bots):
    from django_ergo.bots import messaging
    from django_ergo.conversation.models import ConversationSession

    use_bots()
    sender = ConversationSession.objects.create(user=cook, bot_name="kitchen", metadata={"bot_role": "main"})
    recipient = ConversationSession.objects.create(
        user=cook, bot_name="kitchen", metadata={"bot_role": "thread", "title": "Recorded"}
    )

    def listed():
        return next(row for row in client.get("/api/sessions").json() if row["id"] == str(recipient.id))

    for body in ("First result", "Result after reading"):
        assert not listed()["unread"]
        report = messaging.send(sender, recipient, body, metadata={"reply_mode": "record"})
        assert report.status == "answered"
        assert listed()["unread"]
        assert not recipient.structured_calls.exists()
        client.get(f"/api/sessions/{recipient.id}")
        assert not listed()["unread"]
    assert recipient.messages.count() == 2


@pytest.mark.django_db(transaction=True)
def test_reply_updates_toggle_is_per_chat_and_owner_only(client, cook, bot_folder, use_bots):
    (bot_folder / "bot.yaml").write_text(textwrap.dedent(BOT).replace("orchestration: false", "orchestration: true"))
    use_bots(say("hello"))
    thread = post(client, "/api/bots/kitchen/threads", {"title": "Task"}).json()
    other_thread = post(client, "/api/bots/kitchen/threads", {"title": "Other"}).json()
    url = f"/api/sessions/{thread['id']}"
    assert thread["reply_updates"] is True
    assert post(client, f"{url}/reply-updates", {"enabled": False}).json()["reply_updates"] is False
    # Persisted, and only for this chat.
    assert client.get(url).json()["session"]["reply_updates"] is False
    assert client.get(f"/api/sessions/{other_thread['id']}").json()["session"]["reply_updates"] is True
    from django_ergo.conversation.models import ConversationSession

    # A stale full save of the chat (any metadata writer) cannot undo it.
    stale = ConversationSession.objects.get(pk=thread["id"])
    stale.reply_updates = True
    stale.metadata = {**stale.metadata, "note": "x"}
    stale.save()
    assert ConversationSession.objects.get(pk=thread["id"]).reply_updates is False
    other = get_user_model().objects.create_user("other-updates", password="pw")
    client.force_login(other)
    assert post(client, f"{url}/reply-updates", {"enabled": False}).status_code in (403, 404)
    client.force_login(cook)
    assert post(client, f"{url}/reply-updates", {"enabled": False}).json()["reply_updates"] is False


@pytest.mark.django_db(transaction=True)
def test_explicit_resolve_records_late_reports_and_direct_user_reply_reopens(client, cook, bot_folder, use_bots):
    from django_ergo.bots import archival, messaging
    from django_ergo.conversation.models import ConversationSession, Worker

    (bot_folder / "bot.yaml").write_text(textwrap.dedent(BOT).replace("orchestration: false", "orchestration: true"))
    use_bots(say("User correction handled"))
    thread = post(client, "/api/bots/kitchen/threads", {"title": "Finished outcome"}).json()
    url = f"/api/sessions/{thread['id']}"
    session = ConversationSession.objects.get(pk=thread["id"])
    worker = Worker.objects.create(session=session, bot_name="kitchen", status="running")
    refused = post(client, f"{url}/close")
    assert refused.status_code == 409 and "pending work" in refused.json()["detail"]
    worker.status = "cancelled"
    worker.save(update_fields=["status"])
    assert post(client, f"{url}/close").status_code == 200
    session.refresh_from_db()
    assert archival.explicitly_resolved(session)
    event = messaging.send_event(session, "Stale acknowledgement", source="fixture", source_label="Fixture")
    assert event.status == "answered"
    session.refresh_from_db()
    assert archival.explicitly_resolved(session)
    response = post(client, f"{url}/messages", {"text": "Please correct the delivered result"})
    assert response.status_code == 200
    assert response.json()["text"] == "User correction handled"
    session.refresh_from_db()
    assert session.status == "active"


def _make_delegated_pending_call(session, cook, *, expired: bool = False):
    from datetime import timedelta

    from django_ergo.conversation.models import StructuredCall, StructuredCallStatus

    pending = [{"id": "toolu_del_1", "name": "order", "input": {"item": "milk"}}]
    delta = timedelta(minutes=-5 if expired else 10)
    return StructuredCall.objects.create(
        session=session,
        user=cook,
        kind="chat_reply",
        request="Order milk",
        engine_type="antigravity",
        model_name="agy",
        status=StructuredCallStatus.AWAITING_APPROVAL,
        metadata={
            "pending_approvals": pending,
            "delegate_approval_expires_at": (timezone.now() + delta).isoformat(),
        },
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "payload_kind",
    ["missing_both", "missing_call_id", "missing_approvals"],
)
def test_delegated_approval_requires_shown_call_id_and_shown_approvals(
    client, cook, use_bots, monkeypatch, payload_kind
):
    from django_ergo.conversation.models import ConversationSession

    from ergonaut.api import bots as bots_api

    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()
    session = ConversationSession.objects.get(pk=root["id"])
    call = _make_delegated_pending_call(session, cook)
    pending = call.metadata["pending_approvals"]

    queued = []
    monkeypatch.setattr(bots_api, "queue_turn", lambda session_id, **kwargs: queued.append(kwargs) or True)

    payload = {"approve": True}
    if payload_kind == "missing_call_id":
        payload["shown_approvals"] = pending
    elif payload_kind == "missing_approvals":
        payload["shown_call_id"] = str(call.pk)

    response = post(client, f"/api/sessions/{root['id']}/approvals", payload)
    assert response.status_code == 400
    assert "shown_call_id" in response.json()["detail"]
    call.refresh_from_db()
    assert call.status == "awaiting_approval"
    assert not call.metadata.get("authenticated_approval_decisions")
    assert queued == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("approve", [True, False])
def test_delegated_approval_rejects_non_owner_even_superuser(client, cook, use_bots, monkeypatch, approve):
    from django_ergo.conversation.models import ConversationSession

    from ergonaut.api import bots as bots_api

    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()
    session = ConversationSession.objects.get(pk=root["id"])
    call = _make_delegated_pending_call(session, cook)
    pending = call.metadata["pending_approvals"]

    admin = get_user_model().objects.create_superuser("admin-del", "admin-del@example.com", "pw")
    assert post(client, "/api/auth/login", {"username": "admin-del", "password": "pw"}).status_code == 200
    assert str(admin.pk) != str(cook.pk)

    queued = []
    monkeypatch.setattr(bots_api, "queue_turn", lambda session_id, **kwargs: queued.append(kwargs) or True)

    response = post(
        client,
        f"/api/sessions/{root['id']}/approvals",
        {
            "approve": approve,
            "shown_approvals": pending,
            "shown_call_id": str(call.pk),
        },
    )
    assert response.status_code == 403
    call.refresh_from_db()
    assert call.status == "awaiting_approval"
    assert not call.metadata.get("authenticated_approval_decisions")
    assert queued == []


@pytest.mark.django_db(transaction=True)
def test_delegated_approval_rejects_inactive_owner(client, cook, use_bots):
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.toolkit import approval_pending_digest
    from ninja.errors import HttpError

    from ergonaut.api import bots as bots_api

    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()
    session = ConversationSession.objects.get(pk=root["id"])
    call = _make_delegated_pending_call(session, cook)
    pending = call.metadata["pending_approvals"]
    cook.is_active = False
    cook.save(update_fields=["is_active"])

    with pytest.raises(HttpError) as exc_info:
        bots_api.record_authenticated_approval(
            call.pk,
            cook,
            True,
            [pending[0]["id"]],
            approval_pending_digest(pending),
            {"approve": True, "shown_approvals": pending, "shown_call_id": str(call.pk)},
        )
    assert exc_info.value.status_code == 403
    call.refresh_from_db()
    assert not call.metadata.get("authenticated_approval_decisions")


@pytest.mark.django_db(transaction=True)
def test_delegated_approval_expired_rejects_approve_but_allows_deny(client, cook, use_bots, monkeypatch):
    from django_ergo.conversation.models import ConversationSession

    from ergonaut.api import bots as bots_api

    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()
    session = ConversationSession.objects.get(pk=root["id"])
    call = _make_delegated_pending_call(session, cook, expired=True)
    pending = call.metadata["pending_approvals"]

    queued = []
    monkeypatch.setattr(bots_api, "queue_turn", lambda session_id, **kwargs: queued.append(kwargs) or True)

    approve_resp = post(
        client,
        f"/api/sessions/{root['id']}/approvals",
        {
            "approve": True,
            "shown_approvals": pending,
            "shown_call_id": str(call.pk),
        },
    )
    assert approve_resp.status_code == 409
    assert "expired" in approve_resp.json()["detail"]
    call.refresh_from_db()
    assert call.status == "awaiting_approval"
    assert not call.metadata.get("authenticated_approval_decisions")
    assert queued == []

    deny_resp = post(
        client,
        f"/api/sessions/{root['id']}/approvals",
        {
            "approve": False,
            "shown_approvals": pending,
            "shown_call_id": str(call.pk),
        },
    )
    assert deny_resp.status_code == 200
    assert deny_resp.json()["queued"] is True
    call.refresh_from_db()
    [evidence] = call.metadata["authenticated_approval_decisions"]
    assert evidence["shown_verified"] is True
    assert evidence["decisions"] == {pending[0]["id"]: False}
    assert len(queued) == 1


@pytest.mark.django_db(transaction=True)
def test_delegated_approval_valid_owner_records_shown_verified_and_queues(client, cook, use_bots, monkeypatch):
    from django_ergo.conversation.models import ConversationSession

    from ergonaut.api import bots as bots_api

    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()
    session = ConversationSession.objects.get(pk=root["id"])
    call = _make_delegated_pending_call(session, cook, expired=False)
    pending = call.metadata["pending_approvals"]

    queued = []
    monkeypatch.setattr(bots_api, "queue_turn", lambda session_id, **kwargs: queued.append(kwargs) or True)

    response = post(
        client,
        f"/api/sessions/{root['id']}/approvals",
        {
            "approve": True,
            "shown_approvals": pending,
            "shown_call_id": str(call.pk),
        },
    )
    assert response.status_code == 200
    assert response.json()["queued"] is True
    call.refresh_from_db()
    [evidence] = call.metadata["authenticated_approval_decisions"]
    assert evidence["shown_verified"] is True
    assert evidence["actor_id"] == str(cook.pk)
    assert evidence["decisions"] == {pending[0]["id"]: True}
    assert len(queued) == 1


@pytest.mark.django_db(transaction=True)
def test_parent_chat_request_exposes_approval_call_id_for_delegated_child_approval(client, cook, use_bots, monkeypatch):
    from django_ergo.conversation.models import ConversationSession, ThreadMessage

    from ergonaut.api import bots as bots_api

    use_bots(say("hi"))
    root = post(client, "/api/bots/kitchen/root").json()
    parent = ConversationSession.objects.get(id=root["id"])
    thread = ConversationSession.objects.create(
        user=cook, bot_name="kitchen", parent=parent, metadata={"bot_role": "thread", "title": "Meals"}
    )
    ThreadMessage.objects.create(sender_session=parent, recipient_session=thread, text="Order milk", status="waiting")
    call = _make_delegated_pending_call(thread, cook, expired=False)
    pending = call.metadata["pending_approvals"]

    detail = client.get(f"/api/sessions/{root['id']}").json()
    [req] = detail["requests"]
    assert req["direction"] == "out"
    assert req["status"] == "waiting"
    assert req["approvals"] == pending
    assert req["approval_call_id"] == str(call.pk)

    queued = []
    monkeypatch.setattr(bots_api, "queue_turn", lambda session_id, **kwargs: queued.append(kwargs) or True)

    response = post(
        client,
        f"/api/sessions/{req['other_session_id']}/approvals",
        {
            "decisions": {a["id"]: True for a in req["approvals"]},
            "shown_approvals": req["approvals"],
            "shown_call_id": req["approval_call_id"],
        },
    )
    assert response.status_code == 200
    assert response.json()["queued"] is True
    call.refresh_from_db()
    [evidence] = call.metadata["authenticated_approval_decisions"]
    assert evidence["shown_verified"] is True
    assert evidence["call_id"] == str(call.pk)
    assert evidence["decisions"] == {pending[0]["id"]: True}
    assert len(queued) == 1


def _install_delegated_devbox(tmp_path, settings, monkeypatch, *, fallback="none"):
    from pathlib import Path

    from django_ergo.bots.providers import Providers
    from django_ergo.bots.registry import BotRegistry
    from django_ergo.bots.runtime import Bot
    from django_ergo.conversation.models import ProviderUsage, UsageSync

    owner_name = "cook"
    fake_agy = Path(__file__).resolve().parents[5] / "tests" / "fixtures" / "fake_agy.py"
    command = tmp_path / "agy"
    command.write_text(f'#!/bin/sh\nexec {sys.executable} {fake_agy} "$@"\n')
    command.chmod(0o755)

    bot_dir = tmp_path / "devbox"
    (bot_dir / "tools").mkdir(parents=True, exist_ok=True)
    (bot_dir / "agents.md").write_text("You are devbox.")
    (bot_dir / "tools" / "pantry.py").write_text(textwrap.dedent(TOOLS))
    (bot_dir / "bot.yaml").write_text(
        textwrap.dedent(
            f"""\
            name: devbox
            description: Devbox test bot
            engine: {{type: claude, config: {{model: claude-test}}}}
            tools: [tools/pantry.py]
            chats: {{main: {{skills: [pantry]}}}}
            delegate:
              agent: antigravity
              enabled: true
              owner: {owner_name}
              model: gemini-4-neon-high
              timeout_seconds: 20
              fallback: {fallback}
            permissions: {{users: [{owner_name}]}}
            """
        )
    )
    providers = Providers.from_dict(
        {
            "providers": {
                "claude": {"type": "claude", "transport": "api"},
                "google-ai": {"type": "antigravity", "transport": "cli"},
            }
        }
    )
    bot = Bot.load(bot_dir)
    registry = BotRegistry()
    registry.providers = providers
    registry.add(bot)
    webhooks.set_registry(registry)

    settings.MEDIA_ROOT = str(tmp_path / "media")
    settings.DJANGO_ERGO = {
        **getattr(settings, "DJANGO_ERGO", {}),
        "AGY_DELEGATE_ENABLED": True,
        "AGY_DELEGATE_COMMAND": str(command),
    }
    UsageSync.objects.update_or_create(
        pk=1,
        defaults={"accounts": {"antigravity": {"error": "", "fetched_at": time.time()}}},
    )
    ProviderUsage.objects.update_or_create(
        provider="google-ai",
        defaults={"windows": {"five_hour": {"used": 10.0}, "weekly": {"used": 5.0}}},
    )

    plan_path = tmp_path / "plan.json"
    log_path = tmp_path / "agy.log"
    monkeypatch.setenv("FAKE_AGY_PLAN", str(plan_path))
    monkeypatch.setenv("FAKE_AGY_LOG", str(log_path))

    def set_plan(*steps):
        plan_path.write_text(json.dumps(list(steps)))

    def agy_runs():
        if not log_path.exists():
            return []
        entries = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
        return [entry for entry in entries if "argv" in entry]

    return bot, set_plan, agy_runs


@pytest.mark.django_db(transaction=True)
def test_agy_delegate_attach_and_send_via_api_key_and_session(client, cook, settings, tmp_path, monkeypatch):
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.test import Client
    from django_ergo.conversation.models import ConversationAttachment, ConversationSession, StructuredCall

    from ergonaut.apps.bots import tasks
    from ergonaut.apps.users.models import ApiKey

    try:
        _bot, set_plan, agy_log = _install_delegated_devbox(tmp_path, settings, monkeypatch)
        session_id = post(client, "/api/bots/devbox/root").json()["id"]

        # (a1) Owner API key (ergonaut-remote send --attach <file>) succeeds on agy.
        _, key = ApiKey.issue(cook, "ergonaut-remote")
        api = Client()
        upload_api = api.post(
            f"/api/sessions/{session_id}/attachments",
            {"file": SimpleUploadedFile("trace.txt", b"voice v2 log", content_type="text/plain")},
            HTTP_AUTHORIZATION=f"Bearer {key}",
        )
        assert upload_api.status_code == 200, upload_api.content
        att_api_id = upload_api.json()["id"]

        set_plan({"call": "send_reply", "arguments": {"type": "message", "text": "Got API key attachment."}})
        send_api = api.post(
            f"/api/sessions/{session_id}/messages",
            json.dumps({"text": "Inspect trace", "attachment_ids": [att_api_id]}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {key}",
        )
        assert send_api.status_code == 200, send_api.content
        assert send_api.json()["error"] == "", send_api.json()
        assert send_api.json()["text"] == "Got API key attachment."

        session = ConversationSession.objects.get(pk=session_id)
        first_call = StructuredCall.objects.filter(session=session, kind="chat_reply").latest("created_at")
        assert first_call.status == "completed"
        assert first_call.engine_type == "antigravity"
        assert "delegate_skipped" not in (first_call.metadata or {})
        assert len(agy_log()) == 1
        assert not session.attachments.filter(source="upload").exists()
        bound_api = session.attachments.get(filename="trace.txt")
        assert bound_api.source == "message"
        assert bound_api.message_sequence is not None
        assert session.messages.get(sequence=bound_api.message_sequence).author["authenticated_by"] == (
            "ergonaut_api_key"
        )

        # (a2) Interactive owner session attach + send also succeeds on agy.
        upload_web = client.post(
            f"/api/sessions/{session_id}/attachments",
            {"file": SimpleUploadedFile("ui.txt", b"ui upload", content_type="text/plain")},
        )
        assert upload_web.status_code == 200, upload_web.content
        att_web_id = upload_web.json()["id"]

        set_plan({"call": "send_reply", "arguments": {"type": "message", "text": "Got web attachment."}})
        send_web = post(
            client,
            f"/api/sessions/{session_id}/messages",
            {"text": "Inspect UI upload", "attachment_ids": [att_web_id]},
        )
        assert send_web.status_code == 200, send_web.content
        assert send_web.json()["text"] == "Got web attachment."

        second_call = StructuredCall.objects.filter(session=session, kind="chat_reply").latest("created_at")
        assert second_call.status == "completed"
        assert second_call.engine_type == "antigravity"
        assert len(agy_log()) == 2
        assert not session.attachments.filter(source="upload").exists()
        bound_web = session.attachments.get(filename="ui.txt")
        assert bound_web.source == "message"
        assert bound_web.message_sequence is not None
        assert session.messages.get(sequence=bound_web.message_sequence).author["authenticated_by"] == (
            "ergonaut_session"
        )

        # (a3) Queued async turn (CELERY_TASK_ALWAYS_EAGER=False) followed by run_turn
        #      binds message_sequence and cleans up the upload row with zero orphans.
        settings.CELERY_TASK_ALWAYS_EAGER = False
        monkeypatch.setattr(tasks.run_turn, "delay", lambda *args: None)
        upload_q = api.post(
            f"/api/sessions/{session_id}/attachments",
            {"file": SimpleUploadedFile("queued.txt", b"queued upload", content_type="text/plain")},
            HTTP_AUTHORIZATION=f"Bearer {key}",
        )
        assert upload_q.status_code == 200
        send_q = api.post(
            f"/api/sessions/{session_id}/messages",
            json.dumps({"text": "Queued attachment", "attachment_ids": [upload_q.json()["id"]]}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {key}",
        )
        assert send_q.status_code == 200
        assert send_q.json()["queued"] is True
        # Upload exists at message_sequence=None before worker runs; must not fail owner_only_decision.
        assert ConversationAttachment.objects.filter(session=session, source="upload").count() == 1

        set_plan({"call": "send_reply", "arguments": {"type": "message", "text": "Got queued attachment."}})
        tasks.run_turn(session_id)
        third_call = StructuredCall.objects.filter(session=session, kind="chat_reply").latest("created_at")
        assert third_call.status == "completed"
        assert third_call.engine_type == "antigravity"
        assert len(agy_log()) == 3
        assert not session.attachments.filter(source="upload").exists()
        bound_q = session.attachments.get(filename="queued.txt")
        assert bound_q.source == "message"
        assert bound_q.message_sequence is not None
    finally:
        webhooks.set_registry(load_registry)


@pytest.mark.django_db(transaction=True)
def test_agy_delegate_non_owner_and_spoofed_uploads_fail_closed(
    client, cook, admin_user, settings, tmp_path, monkeypatch
):
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.test import Client
    from django_ergo.conversation.attachments import UPLOAD_ATTRIBUTION_KEY
    from django_ergo.conversation.delegate import owner_only_decision
    from django_ergo.conversation.models import ConversationAttachment, ConversationSession, StructuredCall

    try:
        _bot, set_plan, agy_log = _install_delegated_devbox(tmp_path, settings, monkeypatch, fallback="engine")
        session_id = post(client, "/api/bots/devbox/root").json()["id"]
        session = ConversationSession.objects.get(pk=session_id)

        # Non-owner superuser uploads a file to owner's session.
        admin_client = Client()
        admin_client.force_login(admin_user)
        admin_upload = admin_client.post(
            f"/api/sessions/{session_id}/attachments",
            {"file": SimpleUploadedFile("admin.txt", b"by admin", content_type="text/plain")},
        )
        assert admin_upload.status_code == 200, admin_upload.content

        reason, fallback_allowed = owner_only_decision(session, "cook")
        assert "another participant (django_user)" in reason
        assert fallback_allowed is False

        # Hard refusal blocks agy and never falls back to Claude.
        set_plan({"call": "send_reply", "arguments": {"type": "message", "text": "Must not run."}})
        resp = post(client, f"/api/sessions/{session_id}/messages", {"text": "Hello"})
        assert resp.status_code == 200
        last_call = StructuredCall.objects.filter(session=session, kind="chat_reply").latest("created_at")
        assert last_call.status == "failed"
        assert last_call.error_category == "policy"
        assert "another participant (django_user)" in last_call.error
        assert agy_log() == []

        # Clean session with spoofed uploader_attribution metadata still fails closed.
        clean = ConversationSession.objects.create(user=cook, bot_name="devbox", metadata={"bot_role": "thread"})
        ConversationAttachment.objects.create(
            session=clean,
            source="upload",
            kind="document",
            media_type="text/plain",
            filename="spoof.txt",
            metadata={
                "uploaded_by": cook.username,
                UPLOAD_ATTRIBUTION_KEY: {
                    "kind": "django_user",
                    "ref": str(cook.pk),
                    "authenticated_by": "ergonaut_api_key",
                    "seal": "v1:forged",
                },
            },
        )
        r_spoof, fb_spoof = owner_only_decision(clean, "cook")
        assert "unverified authorship" in r_spoof
        assert fb_spoof is True
    finally:
        webhooks.set_registry(load_registry)


@pytest.mark.django_db(transaction=True)
def test_agy_delegate_pending_upload_after_refusal_or_failure_does_not_poison_session(
    client, cook, settings, tmp_path, monkeypatch
):
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.test import Client
    from django_ergo.conversation.models import ConversationSession, ProviderUsage, StructuredCall

    from ergonaut.apps.users.models import ApiKey

    try:
        bot, set_plan, agy_log = _install_delegated_devbox(tmp_path, settings, monkeypatch, fallback="none")
        session_id = post(client, "/api/bots/devbox/root").json()["id"]
        _, key = ApiKey.issue(cook, "ergonaut-remote")
        api = Client()

        upload = api.post(
            f"/api/sessions/{session_id}/attachments",
            {"file": SimpleUploadedFile("notes.txt", b"pending notes", content_type="text/plain")},
            HTTP_AUTHORIZATION=f"Bearer {key}",
        )
        assert upload.status_code == 200
        att_id = upload.json()["id"]

        # 1. Quota refusal while sending with the upload: upload stays valid, agy does not run.
        ProviderUsage.objects.filter(provider="google-ai").update(
            windows={"five_hour": {"used": 99.0}, "weekly": {"used": 5.0}}
        )
        set_plan({"call": "send_reply", "arguments": {"type": "message", "text": "Should not run"}})
        refused = api.post(
            f"/api/sessions/{session_id}/messages",
            json.dumps({"text": "Try during quota halt", "attachment_ids": [att_id]}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {key}",
        )
        assert refused.status_code == 200
        session = ConversationSession.objects.get(pk=session_id)
        call1 = StructuredCall.objects.filter(session=session, kind="chat_reply").latest("created_at")
        assert call1.status == "failed"
        assert call1.error_category == "policy"
        assert agy_log() == []
        assert session.attachments.filter(id=att_id, source="upload", message_sequence__isnull=True).exists()

        # 2. Runtime error while the valid pending upload exists: does not poison future turns.
        from datetime import timedelta

        StructuredCall.objects.filter(pk=call1.pk).update(created_at=timezone.now() - timedelta(minutes=5))
        ProviderUsage.objects.filter(provider="google-ai").update(
            windows={"five_hour": {"used": 10.0}, "weekly": {"used": 5.0}}
        )
        orig_ask = bot.ask

        async def fail_once(*args, **kwargs):
            raise RuntimeError("transient runtime error")

        monkeypatch.setattr(bot, "ask", fail_once)
        errored = api.post(
            f"/api/sessions/{session_id}/messages",
            json.dumps({"text": "Try during runtime error", "attachment_ids": [att_id]}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {key}",
        )
        assert errored.status_code == 200
        call2 = StructuredCall.objects.filter(session=session, kind="chat_reply").latest("created_at")
        assert call2.status == "failed"
        assert "transient runtime error" in call2.error
        assert session.attachments.filter(id=att_id, source="upload", message_sequence__isnull=True).exists()

        # 3. Subsequent turn succeeds cleanly on agy and binds the pending upload.
        monkeypatch.setattr(bot, "ask", orig_ask)
        set_plan({"call": "send_reply", "arguments": {"type": "message", "text": "Succeeded after recovery."}})
        ok = api.post(
            f"/api/sessions/{session_id}/messages",
            json.dumps({"text": "Retry with attachment", "attachment_ids": [att_id]}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {key}",
        )
        assert ok.status_code == 200
        assert ok.json()["text"] == "Succeeded after recovery."
        call3 = StructuredCall.objects.filter(session=session, kind="chat_reply").latest("created_at")
        assert call3.status == "completed"
        assert call3.engine_type == "antigravity"
        assert len(agy_log()) == 1
        assert not session.attachments.filter(source="upload").exists()
        bound = session.attachments.get(filename="notes.txt")
        assert bound.source == "message"
        assert bound.message_sequence is not None
    finally:
        webhooks.set_registry(load_registry)
