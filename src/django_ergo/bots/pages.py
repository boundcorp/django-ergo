"""Live pages: ``.jhtml`` files are Jinja templates rendered over a bot's tables.

A page is either a file in the bot's folder (``pages/dashboard.jhtml``,
changed through the bot repo like any other file) or a file the bot wrote
into a chat (an attachment). Either way it renders when it's opened, so it
always shows the current rows.

    <h1>Ad spend</h1>
    <p>{{ table("AdStat").filter(date__gte=days_ago(7)).sum("spend") | money }} this week</p>
    {% for row in table("AdStat").order_by("-date").limit(10) %}
      <div>{{ row.date }} {{ row.campaign }} {{ row.spend | money }}</div>
    {% endfor %}

    {{ blocks.metric(label="Installs", table="AdStat", aggregate="sum", field="installs") }}
    {{ blocks.chart(table="AdStat", x="date", y="spend", group="campaign", kind="line") }}

Templates run in Jinja's sandbox and only read: ``table(name)`` gives a
read-only view (filter, exclude, order_by, limit, count, sum, avg, min, max,
group, first, rows), never a queryset. ``{% include %}`` and
``{% extends %}`` load other pages from the bot folder. A page without an
``<html>`` tag is wrapped in a plain layout that has Chart.js and styles for
the blocks.

Rows give dates as ISO strings; the ``as_datetime``, ``seconds_until`` and
``duration`` filters turn them back into something to do math with
(``{{ row.resets_at | seconds_until | duration }}`` shows ``2h 15m``).

``blocks`` (see ``BLOCK_TYPES``) are the building blocks the pages plugin
writes pages from; hand-written pages can use them too.

Every rendered page also gets a small inline bridge script that defines
``window.ergo`` (see ``BRIDGE``). The page can't call the API itself: it runs
in a sandbox with no login. ``ergo.call(name, args)`` asks the app that shows
the page (Ergonaut's page viewer) to run one of the bot's page actions as the
viewer (see ``django_ergo.bots.page_actions``). The bridge also reports which
tables the page read, so the viewer re-renders the page when one changes:

    <button onclick="ergo.call('restock', {item: 'flour', qty: 2})">Restock</button>
    <script>ergo.on("table:Pantry", ev => ergo.reload())</script>
"""

from __future__ import annotations

import datetime as dt
import json
import re
from decimal import Decimal
from typing import TYPE_CHECKING
from typing import Any

if TYPE_CHECKING:
    from collections.abc import Callable

    from django_ergo.bots.runtime import Bot

MAX_ROWS = 1000
PAGE_SUFFIXES = (".jhtml",)
CHART_JS = "https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js"


class PageError(Exception):
    """A page that couldn't render; the message says where and why."""


# -- read-only table views ------------------------------------------------------------


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dt.datetime):
        return value.isoformat(timespec="seconds")
    if isinstance(value, dt.date):
        return value.isoformat()
    return value


class Row(dict):
    """A table row: ``row.field`` and ``row["field"]`` both work in templates."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


class TableView:
    """A read-only, chainable view of one bot table for templates."""

    def __init__(self, model, qs=None, limit: int | None = None):
        # Underscored, so templates (Jinja's sandbox) can't reach the model or queryset.
        self._model = model
        self._qs = qs if qs is not None else model.objects.all()
        self._limit = limit

    @property
    def name(self) -> str:
        return self._model.__name__

    def _with(self, qs=None, limit: int | None = None) -> TableView:
        return TableView(
            self._model,
            self._qs if qs is None else qs,
            self._limit if limit is None else limit,
        )

    def filter(self, **lookups) -> TableView:
        return self._with(self._qs.filter(**lookups))

    def exclude(self, **lookups) -> TableView:
        return self._with(self._qs.exclude(**lookups))

    def order_by(self, *fields: str) -> TableView:
        return self._with(self._qs.order_by(*fields))

    def limit(self, n: int) -> TableView:
        return self._with(limit=max(0, min(int(n), MAX_ROWS)))

    def count(self) -> int:
        return self._qs.count()

    def _aggregate(self, fn, field: str):
        from django.db import models

        value = self._qs.aggregate(v=getattr(models, fn)(field))["v"]
        return _plain(value)

    def sum(self, field: str):
        # None when nothing was reported: unknown, not zero.
        return self._aggregate("Sum", field)

    def avg(self, field: str):
        return self._aggregate("Avg", field)

    def min(self, field: str):
        return self._aggregate("Min", field)

    def max(self, field: str):
        return self._aggregate("Max", field)

    def group(self, *fields: str, **aggregates: str) -> list[Row]:
        """Rows per distinct ``fields``, e.g. ``group("campaign", spend="sum", clicks="sum", n="count")``.

        Each aggregate is ``sum``, ``avg``, ``min``, ``max`` or ``count``;
        ``spend="sum"`` sums the field of that name, ``total="sum:spend"`` names it.
        """
        from django.db import models

        functions = {
            "sum": models.Sum,
            "avg": models.Avg,
            "min": models.Min,
            "max": models.Max,
            "count": models.Count,
        }
        annotations = {}
        for alias, spec in aggregates.items():
            fn, _, field = str(spec).partition(":")
            if fn not in functions:
                msg = f"group: {alias}={spec!r} must be one of {', '.join(functions)}"
                raise PageError(msg)
            annotations[alias] = functions[fn](
                field or (alias if fn != "count" else "pk")
            )
        qs = self._qs.values(*fields).annotate(**annotations).order_by(*fields)
        limit = self._limit or MAX_ROWS
        return [Row({k: _plain(v) for k, v in row.items()}) for row in qs[:limit]]

    def rows(self) -> list[Row]:
        from django_ergo.bots.tables import _row

        limit = self._limit or MAX_ROWS
        return [Row(_row(obj)) for obj in self._qs[:limit]]

    def first(self) -> Row | None:
        found = self.limit(1).rows()
        return found[0] if found else None

    def fields(self) -> list[str]:
        return [f.name for f in self._model._meta.concrete_fields]  # noqa: SLF001

    def __iter__(self):
        return iter(self.rows())

    def __len__(self) -> int:
        return len(self.rows())

    def __bool__(self) -> bool:
        return self._qs.exists()


# -- blocks -------------------------------------------------------------------------------

BLOCK_TYPES = {
    "heading": "text, level (1-3)",
    "markdown": "text (Markdown)",
    "metric": "label, table, aggregate (count|sum|avg|min|max), field, filters, format (number|money|percent)",
    "form": "table, fields, values, submit, title",
    "table": "table, columns (list), filters, order_by (list), limit, title, edit, delete, id",
    "button": "label, action, args, confirm, ask",
    "action_button": "action, label, args, confirm, style (primary|secondary|danger|ghost), refresh (bool), ask",
    "filter_bar": "target_id, fields (list of keys or {key, label, options}), search (bool), placeholder",
    "badge": "text, tone (neutral|info|success|warning|danger)",
    "card_grid": "items (list of {title|label, value, subtitle|description, badge, tone, href, meta, actions}), columns",
    "chart": "table, x, y, kind (line|bar), group (a field: one series per value), aggregate (sum|avg|count), "
    "filters, title",
    "html": "source (raw Jinja/HTML)",
}

ACTION_BUTTON_STYLES = frozenset({"primary", "secondary", "danger", "ghost"})
BADGE_TONES = frozenset({"neutral", "info", "success", "warning", "danger"})
MAX_CARD_GRID_COLUMNS = 6
_ASCII_CONTROL_LIMIT = 32


def _fmt(value, kind: str = "number") -> str:
    if value is None:
        return "—"
    if kind == "money":
        return money(value)
    if kind == "percent":
        return f"{float(value) * 100:.1f}%"
    return number(value)


def money(value) -> str:
    if value is None:
        return "—"
    return f"${float(value):,.2f}"


def as_datetime(value) -> dt.datetime | None:
    """A row's ISO date string back to a datetime, so pages can do date math."""
    if value is None or value == "":
        return None
    if isinstance(value, dt.datetime):
        return value
    if isinstance(value, dt.date):
        return dt.datetime.combine(value, dt.time())
    return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def seconds_until(value) -> float | None:
    """Seconds from now until a date (negative once it's past); None stays None."""
    when = as_datetime(value)
    if when is None:
        return None
    return (when - dt.datetime.now(tz=when.tzinfo)).total_seconds()


DURATION_UNITS = 2


def duration(seconds) -> str:
    """Seconds as the two largest units: ``2h 15m``, ``3d 4h``, ``45s``."""
    if seconds is None:
        return "—"
    total = int(abs(float(seconds)))
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if total >= size or (unit == "s" and not parts):
            parts.append(f"{total // size}{unit}")
            total %= size
        if len(parts) == DURATION_UNITS:
            break
    sign = "-" if float(seconds) < 0 else ""
    return sign + " ".join(parts)


def number(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, float | Decimal) and float(value) != int(float(value)):
        return f"{float(value):,.2f}"
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return str(value)


TABLE_FORM_SCRIPT = r"""<script>
(function () {
  if (window.__ergoTableBlocks) return;
  window.__ergoTableBlocks = true;
  function errors(form, error) {
    form.querySelectorAll("[data-ergo-error]").forEach(function (node) { node.textContent = ""; });
    var fields = {};
    try { fields = (JSON.parse(error.message).field_errors || {}); } catch (_) {}
    Object.keys(fields).forEach(function (name) {
      var node = form.querySelector('[data-ergo-error="' + CSS.escape(name) + '"]');
      if (node) node.textContent = fields[name].join(" ");
    });
    var status = form.querySelector("[data-ergo-status]");
    if (status) status.textContent = Object.keys(fields).length ? "Please correct the highlighted fields." : error.message;
  }
  function values(form) {
    var data = {};
    new FormData(form).forEach(function (value, name) { data[name] = value; });
    form.querySelectorAll('input[type="checkbox"][name]').forEach(function (input) {
      data[input.name] = input.checked;
    });
    return data;
  }
  document.addEventListener("submit", async function (event) {
    var form = event.target.closest("form[data-ergo-action]");
    if (!form) return;
    event.preventDefault();
    var submit = form.querySelector('[type="submit"]');
    if (submit) submit.disabled = true;
    try {
      var args = {table: form.dataset.ergoTable, values: values(form)};
      if (form.dataset.ergoAction === "update") args.id = Number(form.dataset.ergoId);
      await ergo.call("ergo.table." + form.dataset.ergoAction, args);
    } catch (error) {
      errors(form, error);
    } finally {
      if (submit) submit.disabled = false;
    }
  });
  document.addEventListener("click", async function (event) {
    var button = event.target.closest("[data-ergo-delete]");
    if (!button) return;
    button.disabled = true;
    try {
      await ergo.call("ergo.table.delete", {table: button.dataset.ergoTable, id: Number(button.dataset.ergoId)});
    } catch (_) {
      // The bridge presents an action error as a toast; a delete has no field errors.
    } finally {
      button.disabled = false;
    }
  });
})();
</script>"""

ACTION_BUTTON_SCRIPT = r"""<script>
(function () {
  if (window.__ergoActionButtons) return;
  window.__ergoActionButtons = true;
  document.addEventListener("click", async function (event) {
    var button = event.target.closest("[data-ergo-action-button]");
    if (!button || button.disabled) return;
    var control = button.closest(".ergo-action-control");
    var errorNode = control ? control.querySelector("[data-ergo-action-error]") : null;
    if (errorNode) {
      errorNode.textContent = "";
      errorNode.hidden = true;
    }
    var confirmText = button.dataset.ergoConfirm || "";
    if (confirmText && !window.confirm(confirmText)) return;
    var args = {};
    try { args = JSON.parse(button.dataset.ergoArgs || "{}"); } catch (_) {}
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    button.classList.add("is-loading");
    try {
      var result = await ergo.call(button.dataset.ergoActionButton, args);
      if (button.dataset.ergoRefresh === "true" && !(result && result.reload === true)) {
        ergo.reload();
      }
    } catch (error) {
      if (errorNode) {
        errorNode.textContent = (error && error.message) ? error.message : "The action failed";
        errorNode.hidden = false;
      }
    } finally {
      button.disabled = false;
      button.removeAttribute("aria-busy");
      button.classList.remove("is-loading");
    }
  });
})();
</script>"""

FILTER_BAR_SCRIPT = r"""<script>
(function () {
  if (window.__ergoFilterBars) return;
  window.__ergoFilterBars = true;
  function rowText(row) {
    var cells = row.querySelectorAll("td:not([data-ergo-actions])");
    if (!cells.length) return (row.textContent || "").toLowerCase();
    var parts = [];
    cells.forEach(function (td) { parts.push(td.textContent || ""); });
    return parts.join(" ").toLowerCase();
  }
  function cellValue(row, key) {
    var cells = row.querySelectorAll("td[data-ergo-col]");
    for (var i = 0; i < cells.length; i++) {
      if (cells[i].dataset.ergoCol === key) {
        return cells[i].dataset.ergoVal != null ? cells[i].dataset.ergoVal : (cells[i].textContent || "").trim();
      }
    }
    return "";
  }
  function populateSelects(bar, rows) {
    bar.querySelectorAll('select[data-ergo-filter-field][data-ergo-auto-options="true"]').forEach(function (select) {
      var key = select.dataset.ergoFilterField;
      var seen = Object.create(null);
      var values = [];
      rows.forEach(function (row) {
        var val = String(cellValue(row, key) || "").trim();
        if (val && !seen[val]) {
          seen[val] = true;
          values.push(val);
        }
      });
      values.sort(function (a, b) { return a.localeCompare(b); });
      values.forEach(function (val) {
        var option = document.createElement("option");
        option.value = val;
        option.textContent = val;
        select.appendChild(option);
      });
    });
  }
  function syncParams(bar) {
    try {
      var params = new URLSearchParams(window.location.search);
      var targetId = bar.dataset.ergoTarget;
      var prefix = targetId ? targetId + "__" : "";
      var search = bar.querySelector("[data-ergo-filter-search]");
      if (search) {
        if (search.value) params.set(prefix + "q", search.value);
        else params.delete(prefix + "q");
      }
      bar.querySelectorAll("select[data-ergo-filter-field]").forEach(function (select) {
        var paramKey = prefix + "f_" + select.dataset.ergoFilterField;
        if (select.value) params.set(paramKey, select.value);
        else params.delete(paramKey);
      });
      var qs = params.toString();
      var next = window.location.pathname + (qs ? "?" + qs : "") + window.location.hash;
      window.history.replaceState(null, "", next);
    } catch (_) {}
  }
  function restoreParams(bar) {
    try {
      var params = new URLSearchParams(window.location.search);
      var targetId = bar.dataset.ergoTarget;
      var prefix = targetId ? targetId + "__" : "";
      var search = bar.querySelector("[data-ergo-filter-search]");
      if (search && params.has(prefix + "q")) search.value = params.get(prefix + "q") || "";
      bar.querySelectorAll("select[data-ergo-filter-field]").forEach(function (select) {
        var paramKey = prefix + "f_" + select.dataset.ergoFilterField;
        if (params.has(paramKey)) select.value = params.get(paramKey) || "";
      });
    } catch (_) {}
  }
  function emptyNode(target) {
    var node = target.querySelector("[data-ergo-filter-empty]");
    if (!node) {
      node = document.createElement("p");
      node.className = "ergo-filter-empty";
      node.setAttribute("data-ergo-filter-empty", "");
      node.textContent = "No matching rows.";
      node.hidden = true;
      target.appendChild(node);
    }
    return node;
  }
  function apply(bar, updateUrl) {
    var targetId = bar.dataset.ergoTarget;
    var target = targetId ? document.getElementById(targetId) : null;
    if (!target) return;
    var rows = Array.prototype.slice.call(target.querySelectorAll("tbody tr"));
    var search = bar.querySelector("[data-ergo-filter-search]");
    var query = search ? search.value.trim().toLowerCase() : "";
    var activeFields = [];
    bar.querySelectorAll("select[data-ergo-filter-field]").forEach(function (select) {
      if (select.value) activeFields.push([select.dataset.ergoFilterField, select.value]);
    });
    var visible = 0;
    rows.forEach(function (row) {
      var ok = true;
      if (query && rowText(row).indexOf(query) === -1) ok = false;
      for (var i = 0; ok && i < activeFields.length; i++) {
        if (String(cellValue(row, activeFields[i][0]) || "").trim() !== String(activeFields[i][1] || "").trim()) ok = false;
      }
      row.hidden = !ok;
      if (ok) visible++;
    });
    var isActive = Boolean(query || activeFields.length);
    var countNode = bar.querySelector("[data-ergo-filter-count]");
    if (countNode) {
      countNode.textContent = isActive ? ("Showing " + visible + " of " + rows.length) : "";
    }
    var clearBtn = bar.querySelector("[data-ergo-filter-clear]");
    if (clearBtn) clearBtn.disabled = !isActive;
    emptyNode(target).hidden = !(rows.length > 0 && visible === 0);
    if (updateUrl) syncParams(bar);
  }
  function initAll() {
    document.querySelectorAll("[data-ergo-filter-bar]").forEach(function (bar) {
      if (bar.dataset.ergoFilterInit === "true") return;
      bar.dataset.ergoFilterInit = "true";
      var target = bar.dataset.ergoTarget ? document.getElementById(bar.dataset.ergoTarget) : null;
      var rows = target ? Array.prototype.slice.call(target.querySelectorAll("tbody tr")) : [];
      populateSelects(bar, rows);
      restoreParams(bar);
      apply(bar, false);
    });
  }
  document.addEventListener("input", function (event) {
    var search = event.target.closest("[data-ergo-filter-search]");
    if (!search) return;
    var bar = search.closest("[data-ergo-filter-bar]");
    if (bar) apply(bar, true);
  });
  document.addEventListener("change", function (event) {
    var select = event.target.closest("select[data-ergo-filter-field]");
    if (!select) return;
    var bar = select.closest("[data-ergo-filter-bar]");
    if (bar) apply(bar, true);
  });
  document.addEventListener("click", function (event) {
    var clearBtn = event.target.closest("[data-ergo-filter-clear]");
    if (!clearBtn) return;
    var bar = clearBtn.closest("[data-ergo-filter-bar]");
    if (!bar) return;
    var search = bar.querySelector("[data-ergo-filter-search]");
    if (search) search.value = "";
    bar.querySelectorAll("select[data-ergo-filter-field]").forEach(function (select) {
      select.value = "";
    });
    apply(bar, true);
  });
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initAll);
  } else {
    initAll();
  }
})();
</script>"""


class Blocks:
    """The block macros: ``{{ blocks.metric(...) }}`` and friends. Each returns HTML."""

    def __init__(self, page: PageContext):
        self._page = page

    def _view(self, table: str, filters: dict | None = None) -> TableView:
        view = self._page.table(table)
        return view.filter(**filters) if filters else view

    def heading(self, text: str = "", level: int = 2, **_):
        from markupsafe import Markup
        from markupsafe import escape

        level = min(max(int(level or 2), 1), 3)
        return Markup(f"<h{level}>{escape(text)}</h{level}>")  # noqa: S704 — escaped above

    def markdown(self, text: str = "", **_):
        return markdown(text)

    def metric(  # noqa: PLR0913
        self,
        label: str = "",
        table: str = "",
        aggregate: str = "count",
        field: str = "",
        filters=None,
        format="number",  # noqa: A002 — the block field's name
        **_,
    ):
        from markupsafe import Markup
        from markupsafe import escape

        view = self._view(table, filters)
        value = (
            view.count() if aggregate == "count" else getattr(view, aggregate)(field)
        )
        return Markup(  # noqa: S704 — every value is escaped
            f'<div class="ergo-metric"><div class="ergo-metric-value">{escape(_fmt(value, format))}</div>'
            f'<div class="ergo-metric-label">{escape(label)}</div></div>'
        )

    def _form_script(self) -> str:
        if self._page.form_script_added:
            return ""
        self._page.form_script_added = True
        return TABLE_FORM_SCRIPT

    def _action_button_script(self) -> str:
        if self._page.action_script_added:
            return ""
        self._page.action_script_added = True
        return ACTION_BUTTON_SCRIPT

    def _filter_script(self) -> str:
        if self._page.filter_script_added:
            return ""
        self._page.filter_script_added = True
        return FILTER_BAR_SCRIPT

    def _editable_fields(self, table: str, fields=None):
        from django_ergo.bots.tables import writable_fields

        model = self._view(table)._model  # noqa: SLF001 — the view keeps the model private from templates
        if not getattr(model, "page_writes", True):
            msg = f"{model.__name__} does not allow page writes"
            raise PageError(msg)
        available = {field.name: field for field in writable_fields(model)}
        names = list(fields) if fields is not None else list(available)
        unknown = set(names) - set(available)
        if unknown:
            msg = f"{model.__name__} has no writable field(s) {', '.join(sorted(unknown))}"
            raise PageError(msg)
        return model, [available[name] for name in names]

    @staticmethod
    def _input(field, value) -> str:
        from markupsafe import escape

        name = escape(field.name)
        label = escape(field.verbose_name)
        required = " required" if not field.blank and not field.null else ""
        value = _plain(value)
        if field.choices:
            options = [
                f'<option value="{escape(key)}"{" selected" if str(key) == str(value) else ""}>{escape(text)}</option>'
                for key, text in field.flatchoices
            ]
            return f'<label>{label}<select name="{name}"{required}>{"".join(options)}</select></label>'
        kind = field.get_internal_type()
        if kind == "BooleanField":
            return (
                f'<label><input type="checkbox" name="{name}"{" checked" if value else ""}> '
                f"{label}</label>"
            )
        input_type = {
            "DateField": "date",
            "DateTimeField": "datetime-local",
            "TimeField": "time",
            "EmailField": "email",
            "URLField": "url",
            "IntegerField": "number",
            "BigIntegerField": "number",
            "FloatField": "number",
            "DecimalField": "number",
        }.get(kind, "text")
        step = ' step="1"' if input_type == "number" and "Integer" in kind else ""
        if input_type == "number" and not step:
            step = ' step="any"'
        if kind == "TextField":
            return f'<label>{label}<textarea name="{name}"{required}>{escape(value or "")}</textarea></label>'
        return f'<label>{label}<input type="{input_type}" name="{name}" value="{escape(value or "")}"{step}{required}></label>'

    def _form(  # noqa: PLR0913
        self,
        table: str,
        fields,
        values: dict,
        submit: str,
        *,
        action: str,
        row_id: int | None = None,
    ) -> str:
        from markupsafe import escape

        controls = "".join(
            self._input(
                field,
                values.get(
                    field.name, field.get_default() if field.has_default() else ""
                ),
            )
            + f'<span class="ergo-field-error" data-ergo-error="{escape(field.name)}"></span>'
            for field in fields
        )
        id_attr = f' data-ergo-id="{row_id}"' if row_id is not None else ""
        return (
            f'<form class="ergo-form" data-ergo-action="{action}" data-ergo-table="{escape(table)}"{id_attr}>'
            f'{controls}<p class="ergo-form-error" role="alert" data-ergo-status></p>'
            f'<button type="submit">{escape(submit)}</button></form>'
        )

    def form(
        self,
        table: str = "",
        fields=None,
        values=None,
        submit: str = "Add",
        title: str = "",
        **_,
    ):
        from markupsafe import Markup
        from markupsafe import escape

        if values is not None and not isinstance(values, dict):
            msg = "form values must be an object"
            raise PageError(msg)
        from django_ergo.bots.tables import check_generic_writes

        model, editable = self._editable_fields(table, fields)
        try:
            check_generic_writes(model, "add")
        except ValueError as exc:
            raise PageError(str(exc)) from exc
        caption = f"<h3>{escape(title)}</h3>" if title else ""
        return Markup(  # noqa: S704 — form labels and values are escaped
            f"{caption}{self._form_script()}{self._form(table, editable, values or {}, submit, action='add')}"
        )

    def table(  # noqa: PLR0913
        self,
        table: str = "",
        columns=None,
        filters=None,
        order_by=None,
        limit: int = 50,
        title: str = "",
        edit: bool = False,
        delete: bool = False,
        id: str = "",  # noqa: A002 — matches HTML element id attribute
        **_,
    ):
        from markupsafe import Markup
        from markupsafe import escape

        view = self._view(table, filters)
        if order_by:
            view = view.order_by(*order_by)
        rows = view.limit(limit or 50).rows()
        cols = list(
            columns
            or [
                field
                for field in view.fields()
                if field not in ("created_at", "updated_at")
            ]
        )
        from django_ergo.bots.tables import generic_write_allowed

        model = view._model  # noqa: SLF001
        page_writes = getattr(model, "page_writes", True)
        edit = edit and page_writes and generic_write_allowed(model, "update")
        delete = delete and page_writes and generic_write_allowed(model, "delete")
        can_write = edit or delete
        editable = self._editable_fields(table)[1] if can_write and edit else []
        head = "".join(f"<th>{escape(column)}</th>" for column in cols)
        if can_write:
            head += "<th>Actions</th>"
        body = ""
        for row in rows:
            cells = "".join(
                f'<td data-ergo-col="{escape(column)}" '
                f'data-ergo-val="{escape(_filter_value(row.get(column)))}">'
                f"{escape(_cell(row.get(column)))}</td>"
                for column in cols
            )
            if can_write:
                actions = ""
                if edit:
                    actions += (
                        "<details><summary>Edit</summary>"
                        + self._form(
                            table,
                            editable,
                            row,
                            "Save",
                            action="update",
                            row_id=row["id"],
                        )
                        + "</details>"
                    )
                if delete:
                    actions += (
                        f'<button type="button" data-ergo-delete data-ergo-table="{escape(table)}" '
                        f'data-ergo-id="{row["id"]}">Delete</button>'
                    )
                cells += f"<td data-ergo-actions>{actions}</td>"
            body += f"<tr data-ergo-row>{cells}</tr>"
        caption = f"<h3>{escape(title)}</h3>" if title else ""
        script = self._form_script() if can_write else ""
        id_attr = f' id="{escape(str(id))}"' if id else ""
        empty_node = (
            '<p class="ergo-filter-empty" data-ergo-filter-empty hidden>No matching rows.</p>'
            if id
            else ""
        )
        return Markup(  # noqa: S704 — every value is escaped
            f'{caption}{script}<div class="ergo-table"{id_attr}><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>{empty_node}</div>'
        )

    def action_button(  # noqa: PLR0913
        self,
        action: str = "",
        label: str = "",
        args=None,
        confirm: str = "",
        style: str = "secondary",
        refresh: bool | None = None,
        ask: str = "",
        **_,
    ):
        from markupsafe import Markup
        from markupsafe import escape

        if args is not None and not isinstance(args, dict):
            msg = "action_button args must be an object"
            raise PageError(msg)
        if ask:
            action = "ergo.ask"
            args = {**(args or {}), "text": ask}
        if not action:
            msg = "action_button needs an action or ask"
            raise PageError(msg)
        normalized_style = str(style or "").strip().lower()
        safe_style = (
            normalized_style
            if normalized_style in ACTION_BUTTON_STYLES
            else "secondary"
        )
        do_refresh = (not ask) if refresh is None else bool(refresh)
        confirm_attr = f' data-ergo-confirm="{escape(str(confirm))}"' if confirm else ""
        args_attr = escape(json.dumps(args or {}, default=str))
        button_label = escape(str(label or action))
        return Markup(  # noqa: S704 — text, attributes and JSON are escaped
            f"{self._action_button_script()}"
            f'<span class="ergo-action-control">'
            f'<button type="button" class="ergo-action-btn ergo-action-btn--{safe_style}" '
            f'data-ergo-action-button="{escape(str(action))}" '
            f'data-ergo-args="{args_attr}" '
            f'data-ergo-refresh="{"true" if do_refresh else "false"}"{confirm_attr}>'
            f'<span class="ergo-action-btn-label">{button_label}</span>'
            f'<span class="ergo-action-btn-spinner" aria-hidden="true"></span>'
            f"</button>"
            f'<span class="ergo-action-error" role="status" aria-live="polite" data-ergo-action-error hidden></span>'
            f"</span>"
        )

    def filter_bar(
        self,
        target_id: str = "",
        fields=None,
        search: bool = True,
        placeholder: str = "Search...",
        **_,
    ):
        from markupsafe import Markup
        from markupsafe import escape

        target = str(target_id or "").strip()
        if not target:
            msg = "filter_bar needs a target_id"
            raise PageError(msg)
        if fields is None:
            fields = []
        if not isinstance(fields, list | tuple):
            msg = "filter_bar fields must be a list"
            raise PageError(msg)
        parts: list[str] = []
        if search:
            parts.append(
                '<label class="ergo-filter-search">'
                '<span class="ergo-filter-label">Search</span>'
                f'<input type="search" data-ergo-filter-search placeholder="{escape(str(placeholder))}">'
                "</label>"
            )
        parts.extend(_render_filter_field(item) for item in fields)
        parts.append(
            '<button type="button" class="ergo-filter-clear" data-ergo-filter-clear disabled>Clear</button>'
        )
        parts.append(
            '<span class="ergo-filter-count" data-ergo-filter-count aria-live="polite"></span>'
        )
        return Markup(  # noqa: S704 — all attributes and labels are escaped
            f"{self._filter_script()}"
            f'<div class="ergo-filter-bar" data-ergo-filter-bar data-ergo-target="{escape(target)}">'
            f"{''.join(parts)}</div>"
        )

    def badge(self, text: str = "", tone: str = "neutral", **_):
        from markupsafe import Markup
        from markupsafe import escape

        normalized = str(tone or "").strip().lower()
        safe_tone = normalized if normalized in BADGE_TONES else "neutral"
        display = "" if text is None else text
        return Markup(  # noqa: S704 — text is escaped and tone is allowlisted
            f'<span class="ergo-badge ergo-badge--{safe_tone}">{escape(display)}</span>'
        )

    def card_grid(self, items=None, columns: int | None = None, **_):
        from markupsafe import Markup

        if items is None:
            items = []
        if not isinstance(items, list | tuple):
            msg = "card_grid items must be a list"
            raise PageError(msg)
        grid_classes = ["ergo-card-grid"]
        if isinstance(columns, int) and not isinstance(columns, bool):
            clamped = min(max(columns, 1), MAX_CARD_GRID_COLUMNS)
            grid_classes.append(f"ergo-card-grid--cols-{clamped}")
        cards = "".join(self._render_card(item) for item in items)
        return Markup(  # noqa: S704 — every card field is escaped
            f'<div class="{" ".join(grid_classes)}">{cards}</div>'
        )

    def _render_card(self, item: Any) -> str:  # noqa: C901, PLR0912
        from markupsafe import Markup
        from markupsafe import escape

        if not isinstance(item, dict):
            msg = "each card_grid item must be an object"
            raise PageError(msg)
        badge_html = ""
        raw_badge = item.get("badge")
        if isinstance(raw_badge, Markup):
            badge_html = str(raw_badge)
        elif isinstance(raw_badge, dict):
            badge_html = str(
                self.badge(
                    text=raw_badge.get("text", ""),
                    tone=raw_badge.get("tone", item.get("tone", "neutral")),
                )
            )
        elif raw_badge not in (None, ""):
            badge_html = str(
                self.badge(text=str(raw_badge), tone=item.get("tone", "neutral"))
            )

        title = item.get("title")
        label = item.get("label")
        href = _safe_href(item.get("href"))
        header_parts: list[str] = []
        if label not in (None, "") and title not in (None, ""):
            header_parts.append(f'<div class="ergo-card-label">{escape(label)}</div>')
        heading_text = title if title not in (None, "") else label
        if heading_text not in (None, ""):
            escaped_heading = escape(heading_text)
            if href:
                target_attr = (
                    ' target="_blank" rel="noopener noreferrer"'
                    if href.startswith(("http://", "https://"))
                    else ""
                )
                heading_html = (
                    f'<a class="ergo-card-link" href="{escape(href)}"{target_attr}>'
                    f"{escaped_heading}</a>"
                )
            else:
                heading_html = str(escaped_heading)
            css_class = (
                "ergo-card-title" if title not in (None, "") else "ergo-card-label"
            )
            header_parts.append(f'<div class="{css_class}">{heading_html}</div>')
        elif href:
            target_attr = (
                ' target="_blank" rel="noopener noreferrer"'
                if href.startswith(("http://", "https://"))
                else ""
            )
            header_parts.append(
                f'<div class="ergo-card-title"><a class="ergo-card-link" href="{escape(href)}"{target_attr}>{escape(href)}</a></div>'
            )

        top_html = ""
        if header_parts or badge_html:
            top_html = (
                f'<div class="ergo-card-header"><div>{"".join(header_parts)}</div>'
                f"{badge_html}</div>"
            )

        body_parts: list[str] = []
        if item.get("value") is not None and item.get("value") != "":
            body_parts.append(
                f'<div class="ergo-card-value">{escape(item["value"])}</div>'
            )
        if item.get("subtitle") not in (None, ""):
            body_parts.append(
                f'<div class="ergo-card-subtitle">{escape(item["subtitle"])}</div>'
            )
        if item.get("description") not in (None, ""):
            body_parts.append(
                f'<p class="ergo-card-description">{escape(item["description"])}</p>'
            )
        if item.get("meta") not in (None, "", [], {}):
            body_parts.append(_render_card_meta(item["meta"]))
        if item.get("actions"):
            body_parts.append(self._render_card_actions(item["actions"]))
        return f'<article class="ergo-card">{top_html}{"".join(body_parts)}</article>'

    def _render_card_actions(self, actions: Any) -> str:
        from markupsafe import Markup
        from markupsafe import escape

        if not isinstance(actions, list | tuple):
            msg = "card_grid actions must be a list"
            raise PageError(msg)
        rendered: list[str] = []
        for act in actions:
            if isinstance(act, Markup):
                rendered.append(str(act))
            elif isinstance(act, dict):
                rendered.append(str(self.action_button(**act)))
            else:
                rendered.append(str(escape(act)))
        return f'<div class="ergo-card-actions">{"".join(rendered)}</div>'

    def button(
        self,
        label: str = "",
        action: str = "",
        args=None,
        confirm: str = "",
        ask: str = "",
        **_,
    ):
        from markupsafe import Markup
        from markupsafe import escape

        if ask:
            action = "ergo.ask"
            args = {**(args or {}), "text": ask}
        if not action:
            msg = "button needs an action or ask"
            raise PageError(msg)
        if args is not None and not isinstance(args, dict):
            msg = "button args must be an object"
            raise PageError(msg)
        self._page.controls += 1
        button_id = f"ergo-button-{self._page.controls}"
        payload = json.dumps(args or {}).replace("</", "<\\/")
        confirmation = json.dumps(str(confirm)).replace("</", "<\\/")
        return Markup(  # noqa: S704 — text is escaped, arguments are JSON
            f'<button type="button" id="{button_id}">{escape(label)}</button>'
            f"<script>(function(){{var button=document.getElementById({json.dumps(button_id)});"
            f"button.addEventListener('click',async function(){{if({confirmation}&&!window.confirm({confirmation}))return;"
            "button.disabled=true;try{await ergo.call("
            f"{json.dumps(str(action))},{payload});}}catch(_){{}}finally{{button.disabled=false;}}}});}})();</script>"
        )

    def chart(  # noqa: PLR0913
        self,
        table: str = "",
        x: str = "",
        y: str = "",
        kind: str = "line",
        group: str = "",
        aggregate: str = "sum",
        filters=None,
        title: str = "",
        **_,
    ):
        from markupsafe import Markup
        from markupsafe import escape

        view = self._view(table, filters)
        spec = "count" if aggregate == "count" else f"{aggregate}:{y}"
        rows = view.group(*([x, group] if group else [x]), value=spec)
        labels = sorted({r[x] for r in rows}, key=lambda v: (v is None, v))
        series: dict[str, dict] = {}
        for r in rows:
            name = str(r[group]) if group else (y or "count")
            series.setdefault(name, {})[r[x]] = r["value"]
        data = {
            "type": "bar" if kind == "bar" else "line",
            "data": {
                "labels": [str(v) for v in labels],
                "datasets": [
                    {"label": name, "data": [values.get(v) for v in labels]}
                    for name, values in series.items()
                ],
            },
            "options": {"responsive": True, "maintainAspectRatio": False},
        }
        self._page.charts += 1
        chart_id = f"ergo-chart-{self._page.charts}"
        caption = f"<h3>{escape(title)}</h3>" if title else ""
        payload = json.dumps(data).replace("</", "<\\/")
        return Markup(  # noqa: S704 — the payload is JSON with </ escaped
            f'{caption}<div class="ergo-chart"><canvas id="{chart_id}"></canvas></div>'
            f"<script>new Chart(document.getElementById('{chart_id}'), {payload});</script>"
        )

    def html(self, source: str = "", **_):
        from markupsafe import Markup

        return Markup(self._page.render_string(source))  # noqa: S704 — rendered in the sandbox

    def render(self, block: dict):
        kind = str(block.get("type") or "")
        if kind not in BLOCK_TYPES:
            msg = f"Unknown block type {kind!r}; use one of {', '.join(BLOCK_TYPES)}"
            raise PageError(msg)
        return getattr(self, kind)(**{k: v for k, v in block.items() if k != "type"})


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float):
        return number(value)
    return str(value)


def _filter_value(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _safe_href(url: Any) -> str | None:
    from urllib.parse import urlsplit

    if not isinstance(url, str):
        return None
    cleaned = url.strip()
    if (
        not cleaned
        or cleaned.startswith("//")
        or any(ord(ch) < _ASCII_CONTROL_LIMIT for ch in cleaned)
    ):
        return None
    parts = urlsplit(cleaned)
    if parts.scheme and parts.scheme.lower() not in {"http", "https"}:
        return None
    if parts.netloc and parts.scheme.lower() not in {"http", "https"}:
        return None
    return cleaned


def _render_filter_option(option: Any) -> str:
    from markupsafe import escape

    if isinstance(option, dict):
        val = "" if option.get("value") is None else str(option["value"])
        label = str(option.get("label") if option.get("label") is not None else val)
    elif isinstance(option, list | tuple) and len(option) == 2:  # noqa: PLR2004
        val = "" if option[0] is None else str(option[0])
        label = str(option[1])
    else:
        val = "" if option is None else str(option)
        label = val
    return f'<option value="{escape(val)}">{escape(label)}</option>'


def _render_filter_field(item: Any) -> str:
    from markupsafe import escape

    if isinstance(item, str):
        key = item.strip()
        label = key.replace("_", " ").title()
        options = None
    elif isinstance(item, dict):
        key = str(item.get("key") or "").strip()
        label = str(item.get("label") or key.replace("_", " ").title())
        options = item.get("options")
        if options is not None and not isinstance(options, list | tuple):
            msg = "filter_bar field options must be a list"
            raise PageError(msg)
    else:
        msg = "filter_bar fields entries must be strings or objects"
        raise PageError(msg)
    if not key:
        msg = "filter_bar field needs a non-empty key"
        raise PageError(msg)
    rendered_options = (
        "".join(_render_filter_option(opt) for opt in options)
        if options is not None
        else ""
    )
    auto = "true" if options is None else "false"
    return (
        '<label class="ergo-filter-field">'
        f'<span class="ergo-filter-label">{escape(label)}</span>'
        f'<select data-ergo-filter-field="{escape(key)}" data-ergo-auto-options="{auto}">'
        f'<option value="">All</option>{rendered_options}'
        "</select></label>"
    )


def _render_card_meta(meta: Any) -> str:
    from markupsafe import escape

    if isinstance(meta, dict):
        items = "".join(
            f"<span><strong>{escape(k)}:</strong> {escape(v)}</span>"
            for k, v in meta.items()
        )
        return f'<div class="ergo-card-meta">{items}</div>'
    if isinstance(meta, list | tuple):
        parts: list[str] = []
        for entry in meta:
            if isinstance(entry, dict):
                label = entry.get("label", "")
                val = entry.get("value", "")
                parts.append(
                    f"<span><strong>{escape(label)}:</strong> {escape(val)}</span>"
                )
            else:
                parts.append(f"<span>{escape(entry)}</span>")
        return f'<div class="ergo-card-meta">{"".join(parts)}</div>'
    return f'<div class="ergo-card-meta">{escape(meta)}</div>'


def markdown(text: str):
    from markdown_it import MarkdownIt
    from markupsafe import Markup

    # html=False: Markdown can't smuggle raw HTML in.
    rendered = (
        MarkdownIt("commonmark", {"html": False}).enable("table").render(text or "")
    )
    return Markup(rendered)  # noqa: S704


def blocks_source(title: str, blocks: list[dict]) -> str:
    """A .jhtml page made of block calls, one per block (what the pages plugin writes)."""
    lines = [
        "{# Written from blocks by ergo_page_write; edit the blocks or this file. #}"
    ]
    if title:
        lines.append("{{ blocks.heading(text=%s, level=1) }}" % json.dumps(title))  # noqa: UP031
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") not in BLOCK_TYPES:
            msg = f"Each block needs a type: one of {', '.join(BLOCK_TYPES)} (got {block!r})"
            raise PageError(msg)
        if block["type"] == "html":
            lines.append(str(block.get("source") or ""))
            continue
        lines.append("{{ blocks.render(%s) }}" % json.dumps(block))  # noqa: UP031
    return "\n\n".join(lines) + "\n"


# -- rendering ----------------------------------------------------------------------


LAYOUT = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<script>/* ?theme=dark|light from the app that shows this page (Ergonaut's theme toggle) */
document.documentElement.dataset.theme = new URLSearchParams(location.search).get("theme") || "";</script>
<script src="{chart_js}"></script>
<style>
:root {{ --bg:#fff; --fg:#1d1d1f; --muted:#6b6b70; --line:#e4e4e7; --card:#f7f7f8;
  --accent:#4f46e5; --accent-fg:#fff; --danger:#dc2626; --danger-fg:#fff;
  --tone-neutral-bg:#f4f4f5; --tone-neutral-fg:#3f3f46;
  --tone-info-bg:#e0f2fe; --tone-info-fg:#0369a1;
  --tone-success-bg:#dcfce7; --tone-success-fg:#15803d;
  --tone-warning-bg:#fef3c7; --tone-warning-fg:#b45309;
  --tone-danger-bg:#fee2e2; --tone-danger-fg:#b91c1c; }}
@media (prefers-color-scheme: dark) {{ :root:not([data-theme=light]) {{ --bg:#18181b; --fg:#f4f4f5; --muted:#a1a1aa; --line:#3f3f46; --card:#232327;
  --accent:#6366f1; --accent-fg:#fff; --danger:#ef4444; --danger-fg:#fff;
  --tone-neutral-bg:#27272a; --tone-neutral-fg:#d4d4d8;
  --tone-info-bg:#0c4a6e; --tone-info-fg:#7dd3fc;
  --tone-success-bg:#14532d; --tone-success-fg:#86efac;
  --tone-warning-bg:#78350f; --tone-warning-fg:#fcd34d;
  --tone-danger-bg:#7f1d1d; --tone-danger-fg:#fca5a5; }} }}
:root[data-theme=dark] {{ --bg:#1b2534; --fg:#f5f7fb; --muted:#b9c5d8; --line:#3b4b62; --card:#253246; color-scheme:dark;
  --accent:#6366f1; --accent-fg:#fff; --danger:#ef4444; --danger-fg:#fff;
  --tone-neutral-bg:#334155; --tone-neutral-fg:#e2e8f0;
  --tone-info-bg:#0c4a6e; --tone-info-fg:#bae6fd;
  --tone-success-bg:#14532d; --tone-success-fg:#bbf7d0;
  --tone-warning-bg:#78350f; --tone-warning-fg:#fde68a;
  --tone-danger-bg:#7f1d1d; --tone-danger-fg:#fecaca; }}
body {{ background:var(--bg); color:var(--fg); font:15px/1.5 system-ui,sans-serif; margin:0; padding:20px 16px; }}
main {{ max-width:1100px; margin:0 auto; }}
h1 {{ font-size:24px; }} h2 {{ font-size:19px; margin-top:28px; }} h3 {{ font-size:15px; color:var(--muted); }}
.ergo-metric {{ display:inline-block; min-width:150px; margin:0 12px 12px 0; padding:12px 16px; background:var(--card);
  border:1px solid var(--line); border-radius:10px; vertical-align:top; }}
.ergo-metric-value {{ font-size:26px; font-weight:600; }}
.ergo-metric-label {{ color:var(--muted); font-size:13px; }}
.ergo-table {{ overflow-x:auto; margin-bottom:16px; }}
table {{ border-collapse:collapse; width:100%; font-size:14px; }}
th, td {{ text-align:left; padding:6px 10px; border-bottom:1px solid var(--line); white-space:nowrap; }}
th {{ color:var(--muted); font-weight:500; }}
.ergo-chart {{ position:relative; height:300px; margin-bottom:16px; }}
.ergo-form {{ display:grid; gap:8px; max-width:480px; margin:0 0 16px; }}
.ergo-form label {{ display:grid; gap:3px; font-size:13px; color:var(--muted); }}
.ergo-form input, .ergo-form select, .ergo-form textarea {{ box-sizing:border-box; width:100%; padding:6px 8px; color:var(--fg); background:var(--bg); border:1px solid var(--line); border-radius:5px; font:inherit; }}
.ergo-form input[type=checkbox] {{ width:auto; }}
.ergo-form button, .ergo-table button, main > button {{ width:max-content; padding:6px 10px; color:var(--fg); background:var(--card); border:1px solid var(--line); border-radius:5px; font:inherit; cursor:pointer; }}
.ergo-field-error, .ergo-form-error {{ color:#c2410c; font-size:13px; }}
details .ergo-form {{ margin-top:8px; }}
.ergo-action-control {{ display:inline-flex; flex-direction:column; gap:4px; vertical-align:middle; margin:0 6px 6px 0; }}
.ergo-action-btn {{ display:inline-flex; align-items:center; gap:6px; width:max-content; padding:6px 12px; border-radius:6px; font:inherit; font-size:14px; font-weight:500; cursor:pointer; border:1px solid var(--line); background:var(--card); color:var(--fg); }}
.ergo-action-btn--primary {{ background:var(--accent); color:var(--accent-fg); border-color:transparent; }}
.ergo-action-btn--secondary {{ background:var(--card); color:var(--fg); border-color:var(--line); }}
.ergo-action-btn--danger {{ background:var(--danger); color:var(--danger-fg); border-color:transparent; }}
.ergo-action-btn--ghost {{ background:transparent; color:var(--fg); border-color:transparent; }}
.ergo-action-btn--ghost:hover {{ background:var(--card); border-color:var(--line); }}
.ergo-action-btn:disabled {{ opacity:0.6; cursor:not-allowed; }}
.ergo-action-btn-spinner {{ display:none; width:12px; height:12px; border:2px solid currentColor; border-right-color:transparent; border-radius:50%; animation:ergo-spin 0.7s linear infinite; }}
.ergo-action-btn.is-loading .ergo-action-btn-spinner {{ display:inline-block; }}
@keyframes ergo-spin {{ to {{ transform:rotate(360deg); }} }}
.ergo-action-error {{ color:var(--tone-danger-fg); font-size:12px; }}
.ergo-filter-bar {{ display:flex; flex-wrap:wrap; align-items:flex-end; gap:10px; margin:0 0 14px; padding:10px 12px; background:var(--card); border:1px solid var(--line); border-radius:8px; }}
.ergo-filter-search, .ergo-filter-field {{ display:grid; gap:3px; font-size:12px; color:var(--muted); }}
.ergo-filter-search {{ flex:1 1 200px; }}
.ergo-filter-bar input, .ergo-filter-bar select {{ padding:6px 8px; color:var(--fg); background:var(--bg); border:1px solid var(--line); border-radius:5px; font:inherit; font-size:14px; }}
.ergo-filter-clear {{ padding:6px 10px; color:var(--fg); background:var(--bg); border:1px solid var(--line); border-radius:5px; font:inherit; font-size:13px; cursor:pointer; }}
.ergo-filter-clear:disabled {{ opacity:0.5; cursor:default; }}
.ergo-filter-count {{ font-size:12px; color:var(--muted); margin-left:auto; align-self:center; }}
.ergo-filter-empty {{ margin:8px 0 0; color:var(--muted); font-size:14px; }}
.ergo-badge {{ display:inline-block; padding:2px 8px; border-radius:999px; font-size:12px; font-weight:500; line-height:1.4; white-space:nowrap; background:var(--tone-neutral-bg); color:var(--tone-neutral-fg); }}
.ergo-badge--neutral {{ background:var(--tone-neutral-bg); color:var(--tone-neutral-fg); }}
.ergo-badge--info {{ background:var(--tone-info-bg); color:var(--tone-info-fg); }}
.ergo-badge--success {{ background:var(--tone-success-bg); color:var(--tone-success-fg); }}
.ergo-badge--warning {{ background:var(--tone-warning-bg); color:var(--tone-warning-fg); }}
.ergo-badge--danger {{ background:var(--tone-danger-bg); color:var(--tone-danger-fg); }}
.ergo-card-grid {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(220px, 1fr)); gap:12px; margin:0 0 16px; }}
.ergo-card-grid--cols-1 {{ grid-template-columns:1fr; }}
.ergo-card-grid--cols-2 {{ grid-template-columns:repeat(2, minmax(0, 1fr)); }}
.ergo-card-grid--cols-3 {{ grid-template-columns:repeat(3, minmax(0, 1fr)); }}
.ergo-card-grid--cols-4 {{ grid-template-columns:repeat(4, minmax(0, 1fr)); }}
.ergo-card-grid--cols-5 {{ grid-template-columns:repeat(5, minmax(0, 1fr)); }}
.ergo-card-grid--cols-6 {{ grid-template-columns:repeat(6, minmax(0, 1fr)); }}
@media (max-width: 640px) {{ .ergo-card-grid {{ grid-template-columns:1fr; }} }}
.ergo-card {{ display:flex; flex-direction:column; gap:6px; padding:14px 16px; background:var(--card); border:1px solid var(--line); border-radius:10px; min-width:0; }}
.ergo-card-header {{ display:flex; align-items:flex-start; justify-content:space-between; gap:8px; }}
.ergo-card-title {{ font-size:15px; font-weight:600; color:var(--fg); }}
.ergo-card-label {{ font-size:13px; color:var(--muted); }}
.ergo-card-value {{ font-size:24px; font-weight:600; line-height:1.2; }}
.ergo-card-subtitle {{ font-size:13px; color:var(--muted); }}
.ergo-card-description {{ margin:0; font-size:14px; color:var(--fg); }}
.ergo-card-meta {{ display:flex; flex-wrap:wrap; gap:6px 12px; font-size:12px; color:var(--muted); }}
.ergo-card-actions {{ display:flex; flex-wrap:wrap; gap:6px; margin-top:4px; }}
.ergo-card-link {{ color:inherit; text-decoration:underline; text-underline-offset:2px; }}
</style></head>
<body><main>
{body}
</main></body></html>
"""


class PageContext:
    """Everything one render can see."""

    def __init__(self, bot: Bot, user=None):
        self.bot = bot
        self.user = user
        self.charts = 0
        self.controls = 0
        self.form_script_added = False
        self.action_script_added = False
        self.filter_script_added = False
        self.tables_read: dict[str, None] = {}
        # Every table the page read, in order (live refresh watches these).
        self.env = make_environment(bot)
        self.tables = {t.__name__.lower(): t for t in getattr(bot, "tables", [])}

    def table(self, name: str) -> TableView:
        model = self.tables.get(str(name).lower())
        if model is None:
            known = ", ".join(t.__name__ for t in self.tables.values()) or "none"
            msg = f"No table {name!r} (tables: {known})"
            raise PageError(msg)
        self.tables_read[model.__name__] = None
        return TableView(model)

    def globals(self) -> dict:
        from django.conf import settings
        from django.utils import timezone

        now = timezone.localtime() if settings.USE_TZ else dt.datetime.now()  # noqa: DTZ005
        return {
            "table": self.table,
            "tables": [t.__name__ for t in self.tables.values()],
            "blocks": Blocks(self),
            "bot": {
                "name": self.bot.name,
                "description": getattr(self.bot.definition, "description", ""),
            },
            "user": {"username": self.user.get_username()}
            if self.user is not None
            else None,
            "now": now,
            "today": now.date(),
            "days_ago": lambda n: (now - dt.timedelta(days=int(n))).date(),
        }

    def render_string(self, source: str) -> str:
        return self.env.from_string(source, globals=self.globals()).render()


def make_environment(bot: Bot):
    from jinja2 import ChoiceLoader
    from jinja2 import FileSystemLoader
    from jinja2 import StrictUndefined
    from jinja2 import TemplateNotFound
    from jinja2.sandbox import ImmutableSandboxedEnvironment

    class BotFolderLoader(FileSystemLoader):
        """Templates from the bot folder, under the same rule as served files:
        no dotfiles, no Python or YAML, nothing outside the folder."""

        def get_source(self, environment, template):
            if served_path(root, template) is None:
                raise TemplateNotFound(template)
            return super().get_source(environment, template)

    root = getattr(bot.definition, "root_dir", None)
    loader = ChoiceLoader([BotFolderLoader(str(root))]) if root else None
    env = ImmutableSandboxedEnvironment(
        loader=loader, autoescape=True, undefined=StrictUndefined
    )
    env.filters.update(
        money=money,
        number=number,
        markdown=markdown,
        percent=lambda v: _fmt(v, "percent"),
        as_datetime=as_datetime,
        seconds_until=seconds_until,
        duration=duration,
    )
    return env


def render_page(  # noqa: PLR0913
    bot: Bot,
    source: str,
    *,
    user=None,
    title: str = "",
    page_path: str = "",
    asset_url: Callable[[str], str] | None = None,
) -> str:
    """Render ``.jhtml`` source to a full HTML page. Raises PageError with the reason.

    The page gets the ``window.ergo`` bridge (see ``BRIDGE``) with the tables it read.
    A page served from a sandbox can't send its login with asset requests, so for a
    bot-folder page (``page_path``, relative to the bot folder) ``asset_url`` maps a
    bot-relative path to the URL to load it from, and the page's relative ``src`` and
    ``href`` references to folder files (scripts, styles, images, ``url()`` in styles)
    are rewritten with it.
    """
    from jinja2 import TemplateError

    page = PageContext(bot, user)
    try:
        body = page.render_string(source)
    except PageError:
        raise
    except TemplateError as exc:
        where = f" (line {exc.lineno})" if getattr(exc, "lineno", None) else ""
        msg = f"{type(exc).__name__}{where}: {exc}"
        raise PageError(msg) from exc
    except Exception as exc:
        msg = f"{type(exc).__name__}: {exc}"
        raise PageError(msg) from exc
    if "<html" not in body[:500].lower():
        from markupsafe import escape

        body = LAYOUT.format(
            title=escape(title or bot.name), chart_js=CHART_JS, body=body
        )
    if asset_url is not None:
        body = sign_assets(bot, body, page_path, asset_url)
    return inject_bridge(body, list(page.tables_read))


# -- the bridge ---------------------------------------------------------------------------

# Defines window.ergo in every rendered page. It never makes a request: the page runs
# sandboxed (no login, no app API), so it talks to the app that shows it by postMessage.
#   page -> viewer: ergo:call {id, name, args}, ergo:ready {tables, listening}, ergo:reload,
#                   ergo:focus {focused}, ergo:scroll {y}
#   viewer -> page: ergo:result {id, ok, result | error}, ergo:changed {table},
#                   ergo:getscroll, ergo:restore {y}
BRIDGE = r"""(function () {
  var tables = __TABLES__;
  var parent = window.parent !== window ? window.parent : null;
  var pending = {};
  var handlers = {};
  var count = 0;
  var readyTimer = 0;
  var restoreY = null;
  function post(message) { if (parent) parent.postMessage(message, "*"); }
  function canonical(name) {
    var wanted = String(name).toLowerCase();
    for (var i = 0; i < tables.length; i++) if (tables[i].toLowerCase() === wanted) return tables[i];
    return String(name);
  }
  function listening() {
    return Object.keys(handlers)
      .filter(function (key) { return key.indexOf("table:") === 0 && handlers[key].length; })
      .map(function (key) { return key.slice(6); });
  }
  function ready() {
    readyTimer = 0;
    post({type: "ergo:ready", tables: tables, listening: listening()});
  }
  function field(el) {
    return !!el && (/^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName) || el.isContentEditable);
  }
  var ergo = {
    tables: tables,
    call: function (name, args) {
      return new Promise(function (resolve, reject) {
        if (!parent) { reject(new Error("Open this page in Ergonaut to use its buttons")); return; }
        var id = "c" + (++count);
        pending[id] = {resolve: resolve, reject: reject};
        post({type: "ergo:call", id: id, name: String(name), args: args || {}});
      });
    },
    ask: function (text, options) {
      options = options || {};
      return ergo.call("ergo.ask", {text: String(text), chat: options.chat || "main"});
    },
    on: function (event, handler) {
      var key = String(event).indexOf("table:") === 0 ? "table:" + canonical(String(event).slice(6)) : String(event);
      (handlers[key] = handlers[key] || []).push(handler);
      if (key.indexOf("table:") === 0 && !readyTimer) readyTimer = setTimeout(ready, 0);
      return function off() {
        handlers[key] = (handlers[key] || []).filter(function (h) { return h !== handler; });
        if (key.indexOf("table:") === 0 && !readyTimer) readyTimer = setTimeout(ready, 0);
      };
    },
    reload: function () { post({type: "ergo:reload"}); }
  };
  window.ergo = ergo;
  window.addEventListener("message", function (event) {
    var data = event.data;
    if (!parent || event.source !== parent || !data || typeof data.type !== "string") return;
    if (data.type === "ergo:result") {
      var waiting = pending[data.id];
      delete pending[data.id];
      if (!waiting) return;
      if (data.ok) waiting.resolve(data.result); else waiting.reject(new Error(data.error || "The action failed"));
    } else if (data.type === "ergo:changed") {
      (handlers["table:" + canonical(data.table)] || []).slice().forEach(function (handler) {
        try { handler({type: "changed", table: data.table}); } catch (error) { console.error(error); }
      });
    } else if (data.type === "ergo:getscroll") {
      post({type: "ergo:scroll", y: window.scrollY});
    } else if (data.type === "ergo:restore") {
      restoreY = Number(data.y) || 0;
      window.scrollTo(0, restoreY);
    }
  });
  window.addEventListener("load", function () { if (restoreY !== null) window.scrollTo(0, restoreY); });
  document.addEventListener("focusin", function (event) { if (field(event.target)) post({type: "ergo:focus", focused: true}); });
  document.addEventListener("focusout", function (event) { if (field(event.target)) post({type: "ergo:focus", focused: false}); });
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", ready); else ready();
})();"""


def bridge_script(tables: list[str]) -> str:
    """The ``<script>`` that defines ``window.ergo``, told which tables the page read."""
    data = json.dumps(tables).replace("</", "<\\/").replace("<!--", "<\\!--")
    return f"<script>{BRIDGE.replace('__TABLES__', data)}</script>"


def inject_bridge(html: str, tables: list[str]) -> str:
    """Put the bridge first in the page's head (so page scripts can use ``ergo``), whether
    or not the page has its own ``<head>`` or ``<html>``."""
    import re

    script = bridge_script(tables)
    for pattern in (r"<head\b[^>]*>", r"<html\b[^>]*>"):
        found = re.search(pattern, html, flags=re.IGNORECASE)
        if found:
            return html[: found.end()] + script + html[found.end() :]
    return script + html


# -- assets of a sandboxed page -----------------------------------------------------------

ASSET_TAGS = re.compile(
    r"<(?:script|link|img|source|video|audio)\b[^>]*>", re.IGNORECASE
)
ASSET_ATTR = re.compile(
    r"""(?P<head>\b(?:src|href|poster)\s*=\s*)(?P<quote>["'])(?P<url>[^"']*)(?P=quote)""",
    re.IGNORECASE,
)
STYLE_BLOCK = re.compile(
    r"(?P<open><style\b[^>]*>)(?P<css>.*?)(?P<close></style>)",
    re.IGNORECASE | re.DOTALL,
)
STYLE_ATTR = re.compile(
    r"""(?P<head>\bstyle\s*=\s*)(?P<quote>["'])(?P<css>.*?)(?P=quote)""",
    re.IGNORECASE | re.DOTALL,
)
CSS_URL = re.compile(r"""url\(\s*(?P<quote>["']?)(?P<url>[^"')]*)(?P=quote)\s*\)""")


def folder_asset(bot: Bot, page_path: str, reference: str) -> str | None:
    """The bot-relative path a page's relative reference points at, if it's a file
    ``bot_file`` serves (and not a page: pages render with data, so they're never linked
    with a token)."""
    import posixpath
    from urllib.parse import urlsplit

    parts = urlsplit(reference.strip())
    if parts.scheme or parts.netloc or not parts.path or parts.path.startswith("/"):
        return None
    if parts.query:
        return None
    relative = posixpath.normpath(
        posixpath.join(posixpath.dirname(page_path), parts.path)
    )
    if relative.startswith("..") or bot_file(bot, relative) is None:
        return None
    if relative.lower().endswith(PAGE_SUFFIXES):
        return None
    return relative


def sign_assets(
    bot: Bot, html: str, page_path: str, asset_url: Callable[[str], str]
) -> str:
    """Point the page's relative asset references (``src`` and ``href`` of scripts, links,
    images and media; ``url()`` in style blocks and ``style`` attributes) at
    ``asset_url(path)``. Links (``<a href>``), other hosts and missing files are left alone."""
    from urllib.parse import urlsplit

    def target(reference: str) -> str | None:
        relative = folder_asset(bot, page_path, reference)
        if relative is None:
            return None
        fragment = urlsplit(reference.strip()).fragment
        return asset_url(relative) + (f"#{fragment}" if fragment else "")

    def attribute(found: re.Match) -> str:
        new = target(found["url"])
        return (
            found[0]
            if new is None
            else f"{found['head']}{found['quote']}{new}{found['quote']}"
        )

    def css(text: str) -> str:
        return CSS_URL.sub(
            lambda found: found[0]
            if (new := target(found["url"])) is None
            else f"url({found['quote']}{new}{found['quote']})",
            text,
        )

    html = ASSET_TAGS.sub(lambda tag: ASSET_ATTR.sub(attribute, tag[0]), html)
    html = STYLE_BLOCK.sub(lambda m: m["open"] + css(m["css"]) + m["close"], html)
    return STYLE_ATTR.sub(
        lambda m: f"{m['head']}{m['quote']}{css(m['css'])}{m['quote']}", html
    )


def error_page(message: str, title: str = "") -> str:
    from markupsafe import escape

    body = f"<h2>This page couldn't render</h2><pre style='white-space:pre-wrap'>{escape(message)}</pre>"
    return LAYOUT.format(
        title=escape(title or "Page error"), chart_js=CHART_JS, body=body
    )


def page_text(html: str, limit: int = 4000) -> str:
    """A rough text version of a rendered page, for the bot to check its work."""
    import re

    text = re.sub(r"<(script|style)\b.*?</\1>", " ", html, flags=re.S | re.I)
    text = re.sub(r"<(br|/p|/div|/tr|/h\d|/li)\b[^>]*>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    return text[:limit]


# -- pins ---------------------------------------------------------------------------

SERVED_SUFFIXES = {
    ".jhtml": "text/html",
    ".html": "text/html",
    ".htm": "text/html",
    ".mjs": "text/javascript",
    ".js": "text/javascript",
    ".css": "text/css",
    ".json": "application/json",
    ".csv": "text/csv",
    ".md": "text/markdown",
    ".txt": "text/plain",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


def bot_file(bot: Bot, relative: str):
    """A file in the bot folder that may be served to the bot's users, or None.

    Only page and asset types (``SERVED_SUFFIXES``), never Python, YAML or
    dotfiles, and nothing outside the folder.
    """
    return served_path(getattr(bot.definition, "root_dir", None), relative)


def served_path(root, relative: str):
    """``bot_file`` for a bot-folder root: the one rule for what a page may read."""
    from pathlib import Path

    if root is None or not relative:
        return None
    parts = Path(relative).parts
    if (
        any(p.startswith(".") or p == ".." for p in parts)
        or Path(relative).is_absolute()
    ):
        return None
    path = (Path(root) / relative).resolve()
    if not path.is_relative_to(Path(root).resolve()) or not path.is_file():
        return None
    if path.suffix.lower() not in SERVED_SUFFIXES:
        return None
    return path


def session_pins(bot: Bot, session) -> list[dict]:
    """What's pinned in a chat: bot-folder files from ``chats.<name>.pins``, then pinned chat files."""
    chat = bot.chat_name(session)
    definition = bot.definition.chat(chat) if chat else None
    pins = [
        {
            "kind": "bot_file",
            **pin_label(definition, relative),
            "path": relative,
            "exists": bot_file(bot, relative) is not None,
        }
        for relative in (definition.pins if definition else [])
    ]
    pins.extend(
        {
            "kind": "file",
            "name": (row.metadata or {}).get("title") or row.filename,
            "icon": (row.metadata or {}).get("icon") or "",
            "id": str(row.id),
            "filename": row.filename,
            "view": view_kind(row.filename, row.media_type),
        }
        for row in session.attachments.filter(metadata__pinned=True).order_by(
            "created_at"
        )
    )
    return pins


def pin_label(chat, relative: str) -> dict:
    """A bot-folder pin's ``name`` (its title, or the file name) and ``icon`` ("" = by file type)."""
    label = chat.pin_labels.get(relative, {}) if chat else {}
    return {
        "name": label.get("title") or relative.rsplit("/", 1)[-1],
        "icon": label.get("icon", ""),
    }


# -- viewing files ----------------------------------------------------------------------

VIEW_STYLE = (
    "<style>pre{white-space:pre-wrap;word-break:break-word;font:13px/1.5 ui-monospace,monospace;}"
    "img{max-width:100%}</style>"
)
MAX_VIEW_ROWS = 1000


def text_page(title: str, text: str, kind: str = "text") -> str:
    """A file shown as a page: ``markdown`` rendered (raw HTML stays escaped), ``csv`` as a
    table, ``json`` pretty-printed, anything else as preformatted text."""
    import csv
    import io

    from markupsafe import escape

    if kind == "markdown":
        body = str(markdown(text))
    elif kind == "csv":
        rows = list(csv.reader(io.StringIO(text)))[: MAX_VIEW_ROWS + 1]
        head = "".join(f"<th>{escape(c)}</th>" for c in (rows[0] if rows else []))
        cells = "".join(
            "<tr>" + "".join(f"<td>{escape(c)}</td>" for c in row) + "</tr>"
            for row in rows[1:]
        )
        body = f'<div class="ergo-table"><table><thead><tr>{head}</tr></thead><tbody>{cells}</tbody></table></div>'
    else:
        if kind == "json":
            import contextlib

            with contextlib.suppress(ValueError):
                text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
        body = f"<pre>{escape(text)}</pre>"
    return LAYOUT.format(title=escape(title), chart_js=CHART_JS, body=VIEW_STYLE + body)


def view_kind(filename: str, media_type: str) -> str:  # noqa: PLR0911
    """How a file is shown in a viewer: page, image, pdf, media, markdown, csv, json, text,
    or "" (download only)."""
    name = filename.lower()
    if name.endswith(".jhtml"):
        return "page"
    if media_type == "text/html" or name.endswith((".html", ".htm")):
        return "html"
    if media_type in (
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "image/svg+xml",
    ):
        return "image"
    if media_type == "application/pdf":
        return "pdf"
    if media_type.startswith(("audio/", "video/")):
        return "media"
    if name.endswith((".md", ".markdown")) or media_type == "text/markdown":
        return "markdown"
    if name.endswith(".csv") or media_type == "text/csv":
        return "csv"
    if name.endswith(".json") or media_type == "application/json":
        return "json"
    from django_ergo.conversation.attachments import is_text

    return "text" if is_text(media_type) else ""
