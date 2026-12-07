"""Read-only MCP access to a GitLab instance registered in Portal."""
from __future__ import annotations

import json
import os
import re
import ssl
from dataclasses import dataclass
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlsplit, urlunsplit

import httpx
from pydantic import AfterValidator, Field, StringConstraints

from helpers.adapter_auth import AuthProfile, upstream_auth_headers
from helpers.mcp_connector import ResolvedCredential
from helpers.native_mcp import NativeCall, NativeTool, ToolInput, create_native_app

MAX_JSON_BYTES = 1024 * 1024
MAX_FILE_BYTES = 256 * 1024
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=250)]
PositiveId = Annotated[int, Field(ge=1, le=2**63 - 1)]
ProjectName = Annotated[Text, StringConstraints(pattern=r"^[a-zA-Z0-9_.-]+(/[a-zA-Z0-9_.-]+)*$")]


def relative_path(value: str) -> str:
    if "\\" in value or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("Invalid GitLab path")
    if any(part in {"", ".", ".."} for part in value.split("/")):
        raise ValueError("Use a relative GitLab path")
    return value


class Project(ToolInput):
    project: PositiveId | Annotated[ProjectName, AfterValidator(relative_path)] = Field(
        description="Numeric project ID or namespace/project path",
    )


class Page(ToolInput):
    page: int = Field(default=1, ge=1)
    per_page: int = Field(default=20, ge=1, le=50)


class Projects(Page):
    search: Text | None = None


class IssueList(Project, Page):
    state: Literal["opened", "closed", "all"] | None = None


class MergeRequestList(Project, Page):
    state: Literal["opened", "closed", "merged", "locked", "all"] | None = None


class WorkItem(Project):
    iid: PositiveId = Field(description="Issue or merge request number within the project")


class PipelineList(Project, Page):
    ref: Text | None = None


class Pipeline(Project):
    pipeline_id: PositiveId


class RepoFile(Project):
    file_path: Annotated[str, StringConstraints(min_length=1, max_length=1024), AfterValidator(relative_path)]
    ref: Text = "HEAD"


@dataclass(frozen=True, kw_only=True)
class GitLabTool(NativeTool):
    route: str
    fields: tuple[str, ...] = ()


PROJECT_FIELDS = ("id", "name", "path_with_namespace", "description", "web_url", "default_branch", "visibility", "archived")
ITEM_FIELDS = ("id", "iid", "title", "description", "state", "web_url", "labels", "created_at", "updated_at")
MR_FIELDS = (*ITEM_FIELDS, "source_branch", "target_branch", "draft", "merged_at", "merge_status", "detailed_merge_status")
PIPELINE_FIELDS = ("id", "iid", "status", "ref", "sha", "web_url", "created_at", "updated_at", "started_at", "finished_at", "duration")

TOOLS = {
    "gitlab_list_projects": GitLabTool(Projects, "Find projects visible to the current GitLab credential.", route="projects", fields=PROJECT_FIELDS),
    "gitlab_get_project": GitLabTool(Project, "Get project metadata and its default branch.", route="projects/{project}", fields=PROJECT_FIELDS),
    "gitlab_list_issues": GitLabTool(IssueList, "List issues in a GitLab project.", route="projects/{project}/issues", fields=ITEM_FIELDS),
    "gitlab_get_issue": GitLabTool(WorkItem, "Read a GitLab issue by its project issue number.", route="projects/{project}/issues/{iid}", fields=ITEM_FIELDS),
    "gitlab_list_merge_requests": GitLabTool(MergeRequestList, "List merge requests in a GitLab project.", route="projects/{project}/merge_requests", fields=MR_FIELDS),
    "gitlab_get_merge_request": GitLabTool(WorkItem, "Read a GitLab merge request by its project merge request number.", route="projects/{project}/merge_requests/{iid}", fields=MR_FIELDS),
    "gitlab_list_pipelines": GitLabTool(PipelineList, "List GitLab pipelines in a project, optionally for a branch or tag.", route="projects/{project}/pipelines", fields=PIPELINE_FIELDS),
    "gitlab_get_pipeline": GitLabTool(Pipeline, "Read the status and timing of a GitLab pipeline.", route="projects/{project}/pipelines/{pipeline_id}", fields=PIPELINE_FIELDS),
    "gitlab_get_file": GitLabTool(RepoFile, "Read a UTF-8 repository file at a branch, tag, or commit. HEAD uses the default branch.", route="projects/{project}/repository/files/{file_path}/raw"),
}


def gitlab_api_url(source_url: str) -> str:
    source = urlsplit(source_url.strip())
    if (source.scheme != "https" or not source.hostname or source.username is not None
            or source.password is not None or source.query or source.fragment
            or any(ord(char) <= 32 or char == "\\" for char in source_url.strip())):
        raise ValueError("Configure an HTTPS GitLab base URL on the data connector")
    path = source.path.rstrip("/")
    if path:
        relative_path(path.removeprefix("/"))
        if not re.fullmatch(r"/[a-zA-Z0-9_./~-]+", path):
            raise ValueError("Invalid GitLab installation path")
    if not path.endswith("/api/v4"):
        path += "/api/v4"
    source.port  # Reject malformed ports before sending authentication.
    try:
        return str(httpx.URL(urlunsplit((source.scheme, source.netloc, path, "", ""))))
    except httpx.InvalidURL as exc:
        raise ValueError("Invalid GitLab base URL") from exc


def next_page(response: httpx.Response, page: int) -> int | None:
    value = response.headers.get("X-Next-Page", "")
    if not value:
        link = response.links.get("next", {}).get("url", "")
        try:
            value = httpx.URL(link).params.get("page", "")
        except httpx.InvalidURL:
            return None
    if re.fullmatch(r"[0-9]{1,20}", value) and int(value) > page:
        return int(value)
    return None


def select_fields(item: Any, fields: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise ValueError("GitLab returned an unexpected response")
    return {field: item[field] for field in fields if field in item}


async def execute_tool(
    credential: ResolvedCredential, name: str, args: ToolInput, call: NativeCall,
) -> dict[str, Any]:
    base_url = gitlab_api_url(credential.source_url)
    call.stage = "upstream_authentication"
    if credential.auth_type not in {"token", "bearer", "oauth"}:
        raise ValueError("GitLab requires an API access token")
    headers = upstream_auth_headers(credential, profile=AuthProfile(token_header="PRIVATE-TOKEN", token_scheme=""))
    headers["x-portal-request-id"] = call.request_id

    tool = TOOLS[name]
    arguments = args.model_dump(exclude_none=True)
    route = tool.route.format_map({key: quote(str(value), safe="") for key, value in arguments.items()})
    params = {key: arguments[key] for key in ("page", "per_page", "search", "state", "ref") if key in arguments}
    if isinstance(args, RepoFile) and args.ref == "HEAD":
        params.pop("ref")
    ca_bundle = os.environ.get("GITLAB_CA_BUNDLE")
    verify: bool | ssl.SSLContext = True
    if ca_bundle:
        try:
            verify = ssl.create_default_context()
            verify.load_verify_locations(cafile=ca_bundle)
        except OSError as exc:
            raise ValueError("Could not load the GitLab CA bundle") from exc
    timeout = float(os.environ.get("GITLAB_TIMEOUT_SECONDS", "20"))
    max_bytes = MAX_FILE_BYTES if isinstance(args, RepoFile) else MAX_JSON_BYTES
    call.stage = "gitlab_request"
    async with httpx.AsyncClient(timeout=timeout, verify=verify, follow_redirects=False) as client:
        async with client.stream("GET", f"{base_url}/{route}", headers=headers, params=params) as response:
            response.raise_for_status()
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=16384):
                if len(body) + len(chunk) > max_bytes:
                    raise ValueError("GitLab response exceeds the configured size limit")
                body.extend(chunk)

    if isinstance(args, RepoFile):
        if b"\0" in body:
            raise ValueError("GitLab repository file is binary")
        return {"file_path": args.file_path, "ref": args.ref, "content": body.decode("utf-8-sig")}
    data = json.loads(body)
    if isinstance(args, Page):
        if not isinstance(data, list):
            raise ValueError("GitLab returned an unexpected list response")
        return {"items": [select_fields(item, tool.fields) for item in data], "next_page": next_page(response, args.page)}
    return select_fields(data, tool.fields)


app = create_native_app("GitLab", TOOLS, execute_tool)
