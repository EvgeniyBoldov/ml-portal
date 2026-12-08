"""MCP tools for a Portal-bound Outlook / Exchange Online mailbox."""
from __future__ import annotations

import hmac
import json
import os
import re
import secrets
from typing import Annotated, Any
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID

import httpx
from pydantic import Field, StringConstraints

from helpers.adapter_auth import upstream_auth_headers
from helpers.mcp_connector import ResolvedCredential
from helpers.native_mcp import NativeCall, NativeTool, ToolInput, create_native_app

GRAPH_ORIGIN = "https://graph.microsoft.com"
GRAPH_HOST = "graph.microsoft.com"
CURSOR_KEY = secrets.token_bytes(32)
MESSAGE_FIELDS = "id,subject,from,receivedDateTime,isRead,hasAttachments,webLink"
NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]


class ListMessages(ToolInput):
    limit: int = Field(default=20, ge=1, le=50)
    cursor: str | None = Field(default=None, min_length=1, max_length=8192, description="next_cursor from the previous inbox page")


class GetMessage(ToolInput):
    message_id: NonBlank


class SendMail(ToolInput):
    to: list[Annotated[str, StringConstraints(strip_whitespace=True, max_length=320, pattern=r"^[^@\s]+@[^@\s]+$")]] = Field(min_length=1, max_length=50)
    subject: NonBlank
    body: str = Field(min_length=1, max_length=50000)


TOOLS = {
    "outlook_list_messages": NativeTool(ListMessages, "List recent messages in the linked Outlook inbox."),
    "outlook_get_message": NativeTool(GetMessage, "Read a linked Outlook mailbox message by ID, including its plain-text body."),
    "outlook_send_mail": NativeTool(SendMail, "Send a plain-text email from the linked Outlook mailbox.", read_only=False),
}


def mailbox_url(credential: ResolvedCredential) -> str:
    source = urlsplit(credential.source_url.strip())
    path = unquote(source.path.rstrip("/"))
    if source.scheme != "https" or source.netloc.lower() != GRAPH_HOST or source.query or source.fragment:
        raise ValueError("Configure a Microsoft Graph mailbox URL on the data connector")
    if path == "/v1.0/me" and credential.auth_type in {"bearer", "token"}:
        return GRAPH_ORIGIN + path
    match = re.fullmatch(r"/v1\.0/users/([A-Za-z0-9_@.#+-]+)", path)
    if match and match[1] not in {".", ".."}:
        return f"{GRAPH_ORIGIN}/v1.0/users/{quote(match[1], safe='@')}"
    raise ValueError("Configure a Microsoft Graph users mailbox URL on the data connector")


def sign_inbox_link(url: str, mailbox: str, credential: ResolvedCredential) -> str:
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc.lower() != GRAPH_HOST or parsed.fragment
            or not parsed.path.startswith("/v1.0/") or not parsed.query or len(url) > 8000):
        raise ValueError("Invalid Microsoft Graph inbox continuation")
    binding = json.dumps([credential.instance_id, credential.credential_id, mailbox, url])
    signature = hmac.digest(CURSOR_KEY, binding.encode(), "sha256").hex()
    return f"{signature}.{url}"


async def graph_headers(client: httpx.AsyncClient, credential: ResolvedCredential) -> dict[str, str]:
    if credential.auth_type in {"bearer", "token"}:
        return upstream_auth_headers(credential)
    if credential.auth_type != "oauth":
        raise ValueError("Unsupported Outlook credential type")
    tenant = UUID(os.environ.get("OUTLOOK_TENANT_ID", ""))
    client_id = credential.payload.get("client_id")
    client_secret = credential.payload.get("client_secret")
    if not isinstance(client_id, str) or not client_id or not isinstance(client_secret, str) or not client_secret:
        raise ValueError("Outlook OAuth requires client_id and client_secret")
    response = await client.post(
        f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
        data={"grant_type": "client_credentials", "scope": f"{GRAPH_ORIGIN}/.default",
              "client_id": client_id, "client_secret": client_secret},
    )
    data = response.raise_for_status().json()
    token = data.get("access_token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
        raise ValueError("Microsoft Entra did not return a usable access token")
    return {"Authorization": f"Bearer {token}"}


async def execute_graph(
    client: httpx.AsyncClient, mailbox: str, args: ToolInput, headers: dict[str, str],
    credential: ResolvedCredential,
) -> dict[str, Any]:
    if isinstance(args, ListMessages):
        inbox = f"{mailbox}/mailFolders/inbox/messages"
        if args.cursor:
            _, separator, link = args.cursor.partition(".")
            if not separator or not hmac.compare_digest(args.cursor.encode(), sign_inbox_link(link, mailbox, credential).encode()):
                raise ValueError("Invalid or expired Outlook inbox cursor")
            response = await client.get(link, headers=headers)
        else:
            response = await client.get(inbox, headers=headers, params={
                "$top": args.limit, "$select": MESSAGE_FIELDS, "$orderby": "receivedDateTime desc",
            })
        data = response.raise_for_status().json()
        if not isinstance(data, dict) or not isinstance(data.get("value"), list):
            raise ValueError("Invalid inbox response from Microsoft Graph")
        next_link = data.get("@odata.nextLink")
        cursor = sign_inbox_link(next_link, mailbox, credential) if isinstance(next_link, str) else None
        return {"messages": data["value"], "next_cursor": cursor}
    if isinstance(args, GetMessage):
        if not re.fullmatch(r"[A-Za-z0-9_+=/-]+", args.message_id):
            raise ValueError("Invalid Outlook message ID")
        response = await client.get(
            f"{mailbox}/messages/{quote(args.message_id, safe='')}",
            headers={**headers, "Prefer": 'outlook.body-content-type="text"'},
            params={"$select": f"{MESSAGE_FIELDS},body"},
        )
        data = response.raise_for_status().json()
        if not isinstance(data, dict):
            raise ValueError("Invalid message response from Microsoft Graph")
        return data

    assert isinstance(args, SendMail)
    response = await client.post(f"{mailbox}/sendMail", headers=headers, json={"message": {
        "subject": args.subject,
        "body": {"contentType": "Text", "content": args.body},
        "toRecipients": [{"emailAddress": {"address": address}} for address in args.to],
    }})
    response.raise_for_status()
    if response.status_code != 202:
        raise ValueError("Microsoft Graph did not confirm acceptance of the send request")
    return {"accepted": True}


async def execute_tool(
    credential: ResolvedCredential, _tool: str, args: ToolInput, call: NativeCall,
) -> dict[str, Any]:
    mailbox = mailbox_url(credential)
    async with httpx.AsyncClient(
        timeout=float(os.environ.get("OUTLOOK_TIMEOUT_SECONDS", "20")), follow_redirects=False,
    ) as client:
        call.stage = "upstream_authentication"
        headers = await graph_headers(client, credential)
        call.stage = "graph_request"
        return await execute_graph(client, mailbox, args, headers, credential)


app = create_native_app("Outlook", TOOLS, execute_tool)
