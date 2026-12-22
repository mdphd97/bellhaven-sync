"""Read every Bellhaven location from the public website.

If anything looks incomplete this raises ScrapeError. A half-read site would
make healthy accounts look as if they had been dropped.
"""

import re
from dataclasses import dataclass

import httpx
from bs4 import BeautifulSoup

COMMUNITY = re.compile(r"/communities/[a-z0-9-]+")
CITY_LINE = re.compile(r"(.+), ([A-Z]{2}) (\d{5})")


class ScrapeError(Exception):
    pass


@dataclass(frozen=True)
class Location:
    slug: str
    name: str
    street: str
    city: str
    state: str
    zip: str
    care: tuple[str, ...]
    admin: str = ""
    phone: str = ""


def _page(client: httpx.Client, path: str) -> BeautifulSoup:
    try:
        response = client.get(path)
        response.raise_for_status()
    except httpx.HTTPError as error:
        raise ScrapeError(f"Could not read {path} ({type(error).__name__})") from error
    return BeautifulSoup(response.text, "html.parser")


def _community_links(soup: BeautifulSoup, selector: str) -> list[str]:
    return [a["href"] for a in soup.select(selector) if COMMUNITY.fullmatch(a["href"])]


def _directory(client: httpx.Client) -> list[str]:
    found: list[str] = []
    visited: set[str] = set()
    path: str | None = "/communities"
    stated = None
    # Follow "Next" rather than counting pages: asking for a page past the end repeats the last one.
    while path and path not in visited:
        visited.add(path)
        soup = _page(client, path)
        count = re.search(r"(\d+) communities listed", soup.get_text(" "))
        if not count:
            raise ScrapeError(f"{path} does not say how many communities are listed; has the layout changed?")
        stated = int(count[1])
        found += _community_links(soup, ".card h3 a[href]")
        path = next((a["href"] for a in soup.select(".pager a[href]") if "Next" in a.get_text()), None)
    if not found or len(set(found)) != stated:
        raise ScrapeError(f"Directory says {stated} communities but {len(set(found))} were found")
    return found


def _location(client: httpx.Client, path: str) -> Location:
    soup = _page(client, path)
    details = {dt.get_text(strip=True): dt.find_next_sibling("dd") for dt in soup.select("dl.detail dt")}
    heading, address, care = soup.h1, details.get("Address"), details.get("Care Offerings")
    lines = list(address.stripped_strings) if address else []
    place = CITY_LINE.fullmatch(lines[1]) if len(lines) == 2 else None
    offerings = tuple(b.get_text(strip=True) for b in care.select(".badge")) if care else ()
    name = heading.get_text(strip=True) if heading else ""
    if not (name and place and offerings and all(offerings)):
        raise ScrapeError(f"{path} is missing a name, address or care offering; has the layout changed?")

    def text(key: str) -> str:
        return details[key].get_text(strip=True) if details.get(key) else ""

    return Location(
        slug=path.rsplit("/", 1)[1],
        name=name,
        street=lines[0],
        city=place[1],
        state=place[2],
        zip=place[3],
        care=offerings,
        admin=text("Administrator"),
        phone=text("Phone"),
    )


def fetch_locations(client: httpx.Client) -> list[Location]:
    paths = _directory(client)
    # New communities are announced on these pages before they reach the directory (Findlay was).
    for page in ("/", "/about"):
        paths += _community_links(_page(client, page), "a[href]")
    return [_location(client, path) for path in dict.fromkeys(paths)]
