"""MCP 4.2: the consent page's contract and the Connected apps list."""

import datetime as dt

from pydantic import Field

from app.schemas import ApiModel


class ConsentRequest(ApiModel):
    """What the consent page shows about a signed authorization request."""

    client_name: str | None = Field(description="What the app calls itself (self-reported)")
    redirect_host: str = Field(description="Where the app sends you back, e.g. chatgpt.com")


class ConsentAnswer(ApiModel):
    request: str = Field(min_length=10, max_length=4000)
    allow: bool


class ConsentRedirect(ApiModel):
    redirect_to: str = Field(description="The app's redirect URI with `code` or `error`")


class ConnectedApp(ApiModel):
    id: str
    name: str | None = Field(description="What the app calls itself (self-reported)")
    connected_at: dt.datetime
    last_used_at: dt.datetime | None


class ConnectedApps(ApiModel):
    apps: list[ConnectedApp]
