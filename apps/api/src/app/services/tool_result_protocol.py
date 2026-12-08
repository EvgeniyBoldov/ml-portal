"""Explicit source adapters and the runtime dataset protocol."""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator


class ResultMeta(BaseModel):
    model_config = ConfigDict(extra="allow")
    source: str | None = None
    total: int | None = Field(default=None, ge=0, validation_alias=AliasChoices("total", "count"))
    has_next: bool | None = None
    next_arguments: dict[str, Any] | None = None
    complete: bool | None = None


class ResultPage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: list[Any]
    meta: ResultMeta = Field(default_factory=ResultMeta)

    @model_validator(mode="after")
    def validate_coverage(self) -> "ResultPage":
        if self.meta.has_next is True and not self.meta.next_arguments:
            raise ValueError("next page requires executable continuation arguments")
        if self.meta.complete is True and (self.meta.has_next is True or
                (self.meta.total is not None and len(self.value) < self.meta.total)):
            raise ValueError("complete source coverage conflicts with pagination or total")
        return self


def unwrap_confluence_result(payload: Any, source_tool: str) -> Any:
    """Decode the one FastMCP string envelope used by the native Confluence tools."""
    if (source_tool not in {"confluence_search", "confluence_get_page"}
            or not isinstance(payload, dict) or set(payload) != {"result"}
            or not isinstance(payload["result"], str)):
        return payload
    try:
        decoded = json.loads(payload["result"])
    except ValueError:
        return payload
    expected_type = list if source_tool == "confluence_search" else dict
    return decoded if isinstance(decoded, expected_type) else payload


def normalize_result(payload: Any, source_tool: str, arguments: dict[str, Any]) -> ResultPage:
    """Never infer collection paths from arbitrary JSON. Known adapters own them."""
    payload = unwrap_confluence_result(payload, source_tool)
    # FastMCP represents string-returning Jira tools as structuredContent
    # {"result": "<JSON>"}. Decode exactly this one published envelope for
    # known Jira sources; never search inside arbitrary objects or records.
    if (source_tool in {"jira_search", "jira_search_issues", "jira_get_project_issues", "jira_list_issues", "jira_get_issue"}
            and isinstance(payload, dict) and set(payload) == {"result"}
            and isinstance(payload["result"], str)):
        try:
            payload = json.loads(payload["result"], parse_float=Decimal)
        except ValueError as exc:
            raise ValueError("Jira string result must contain a JSON object") from exc
        if not isinstance(payload, dict):
            raise ValueError("Jira string result must contain a JSON object")
    if isinstance(payload, dict) and set(payload) == {"value", "meta"}:
        return ResultPage.model_validate(payload)
    if source_tool == "netbox_search_objects":
        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
            raise ValueError("NetBox search response must contain per-type results")
        pages = []
        types = []
        for group in payload["results"]:
            if not isinstance(group, dict) or not isinstance(group.get("object_type"), str):
                raise ValueError("NetBox search group must declare its object_type")
            types.append(group["object_type"])
            pages.append(normalize_result(group, "netbox_get_objects", arguments))
        expected = arguments.get("object_types") or payload.get("searched_types") or types
        errors = payload.get("errors", [])
        if not isinstance(errors, list) or len(set(types)) != len(types):
            raise ValueError("Invalid NetBox search type/error metadata")
        successful = not errors and set(types) == set(expected)
        totals = [page.meta.total for page in pages]
        total = sum(totals) if successful and all(value is not None for value in totals) else None
        continuations = [page.meta.next_arguments for page in pages if page.meta.has_next]
        offsets = {item["offset"] for item in continuations}
        if len(offsets) > 1:
            raise ValueError("NetBox search continuations disagree on the next offset")
        more = True if continuations else (False if all(page.meta.has_next is False for page in pages) else None)
        complete = all(page.meta.complete is True for page in pages) if successful else False
        if successful and any(page.meta.complete is None for page in pages):
            complete = None
        return ResultPage(value=[item for page in pages for item in page.value],
            meta=ResultMeta(source="netbox", total=total, has_next=more,
                complete=complete, next_arguments={**arguments, "offset": next(iter(offsets))} if offsets else None,
                searched_types=list(expected), successful_types=types, errors=errors,
                coverage_incomplete=not successful))
    if source_tool in {"netbox_get_objects", "netbox_get_device", "netbox_search_devices", "netbox_list_sites"}:
        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
            raise ValueError("NetBox collection response must contain a results array")
        items = payload["results"]
        total = ResultMeta.model_validate({"total": payload.get("count")}).total
        more = bool(payload["next"]) if "next" in payload else None
        next_args = None
        if more:
            from urllib.parse import parse_qs, urlparse
            params = parse_qs(urlparse(str(payload["next"])).query)
            if "offset" not in params:
                raise ValueError("NetBox continuation is missing offset")
            next_args = {**arguments, "offset": int(params["offset"][0])}
            if next_args["offset"] <= int(arguments.get("offset", 0)):
                raise ValueError("NetBox continuation must advance the offset")
            if "limit" in params:
                next_args["limit"] = int(params["limit"][0])
        # Exact lookup intentionally returns only its matching page.
        start = int(arguments.get("offset", 0))
        if more is None and total is None:
            complete = None
        else:
            complete = not more and start == 0 and (total is None or len(items) >= total)
        return ResultPage(value=items, meta=ResultMeta(source="netbox", total=total,
            has_next=more, next_arguments=next_args, complete=complete))
    if source_tool in {
        "jira_search_issues",
        "jira_search",
        "jira_get_project_issues",
        "jira_list_issues",
    }:
        if not isinstance(payload, dict) or not isinstance(payload.get("issues"), list):
            raise ValueError("Jira search response must contain an issues array")
        items = payload["issues"]
        try:
            start = int(payload.get("startAt", payload.get("start_at", arguments.get("start_at", 0))))
        except (TypeError, ValueError):
            start = max(0, int(arguments.get("start_at") or 0))
        if start < 0:
            start = max(0, int(arguments.get("start_at") or 0))
        raw_total = payload.get("total")
        total = raw_total if isinstance(raw_total, int) and not isinstance(raw_total, bool) and raw_total >= 0 else None
        page_token_key = next((key for key in ("nextPageToken", "next_page_token") if key in payload), None)
        page_token = payload.get(page_token_key) if page_token_key else None
        next_start = start + len(items)
        more = bool(page_token) if page_token_key else (
            next_start < total if total is not None else None
        )
        if more and not items:
            raise ValueError("Jira returned an empty page without advancing its continuation")
        nested_complete = all(_nested_jira_records_complete(item) for item in items)
        complete = (not more and start == 0 and nested_complete) if more is not None else None
        next_arguments = None
        if more:
            next_arguments = {**arguments, "start_at": next_start}
            if page_token:
                next_arguments["page_token"] = page_token
        return ResultPage(value=items, meta=ResultMeta(source="jira", total=total,
            has_next=more, next_arguments=next_arguments,
            complete=complete, coverage_incomplete=not nested_complete))
    if source_tool == "jira_get_issue" and isinstance(payload, dict):
        requested = {item.strip() for item in str(arguments.get("fields") or "").split(",")}
        included = {item.strip() for item in str(arguments.get("include") or "").split(",")}
        fields = payload.get("fields") if isinstance(payload.get("fields"), dict) else {}
        missing_subtasks = (bool(requested & {"subtasks", "*all"}) or "subtasks" in included) and (
            "subtasks" not in payload and "subtasks" not in fields)
        return ResultPage(value=[payload], meta=ResultMeta(source="jira",
            complete=False if missing_subtasks else None,
            **({"missing_requested_fields": ["subtasks"], "coverage_incomplete": True}
               if missing_subtasks else {})))
    if source_tool in {"execute_sql", "sql.execute_sql", "collection.sql.execute"}:
        if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list):
            raise ValueError("SQL MCP response must contain a rows array")
        truncated = bool(payload.get("truncated"))
        return ResultPage(value=payload["rows"], meta=ResultMeta(source="sql",
            total=None if truncated else len(payload["rows"]), has_next=None if truncated else False,
            complete=not truncated, truncated=truncated, columns=payload.get("columns", [])))
    if source_tool in {"collection_search", "collection.search", "collection.table.search"}:
        if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list):
            raise ValueError("Collection search response must contain a rows array")
        try:
            offset = max(0, int(arguments.get("offset") or 0))
        except (TypeError, ValueError):
            raise ValueError("Collection search offset must be an integer")
        total = payload.get("total")
        has_next = payload.get("has_more")
        if not isinstance(total, int) or isinstance(total, bool) or total < 0:
            total = None
        if not isinstance(has_next, bool):
            has_next = (offset + len(payload["rows"]) < total) if total is not None else None
        if has_next and not payload["rows"]:
            raise ValueError("Collection search returned an empty page without advancing its continuation")
        complete = (has_next is False and offset == 0 and
                    (total is None or len(payload["rows"]) >= total))
        next_arguments = ({**arguments, "offset": offset + len(payload["rows"])}
                          if has_next else None)
        return ResultPage(value=payload["rows"], meta=ResultMeta(source="collection", total=total,
            has_next=has_next, next_arguments=next_arguments,
            complete=complete))
    # Generic adapters preserve unknown objects, scalars and null as records.
    # Their pagination state is unknown until they publish explicit metadata.
    return ResultPage(value=payload if isinstance(payload, list) else [payload],
                      meta=ResultMeta(source=source_tool, complete=None))


def _nested_jira_records_complete(value: Any) -> bool:
    """Keep the legacy completeness contract for nested Jira collections."""
    if isinstance(value, dict):
        for key in ("issues", "comments", "worklogs", "values", "results"):
            items = value.get(key)
            total = value.get("total", value.get("count"))
            if isinstance(items, list) and isinstance(total, int):
                try:
                    offset = int(value.get("startAt") or value.get("start_at") or 0)
                except (TypeError, ValueError):
                    return False
                if offset != 0 or total > len(items):
                    return False
        return all(_nested_jira_records_complete(item) for item in value.values())
    if isinstance(value, list):
        return all(_nested_jira_records_complete(item) for item in value)
    return True
