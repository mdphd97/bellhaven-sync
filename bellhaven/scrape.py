"""Read every Bellhaven location from the public website, and judge whether that reading is complete.

A page that can't be read raises ScrapeError. A reading that is internally sound but doesn't add up to what
the website claims is returned with `problems`, so that nothing is concluded from a location being absent.
"""

import re
from dataclasses import dataclass, field

import httpx
from bs4 import BeautifulSoup

from bellhaven import net
from bellhaven.config import DIRECTORY, SUPPLEMENTAL
from bellhaven.identity import norm_name, norm_street, norm_zip

LONGEST_DIRECTORY = 200  # pages
DIRECTORY_PAGE = re.compile(re.escape(DIRECTORY) + r"(\?[\w=&-]*)?")
COMMUNITY = re.compile(r"/communities/[a-z0-9-]+")
CITY_LINE = re.compile(r"(.+), ([A-Z]{2}) (\d{5})(?:-\d{4})?")
LISTED = re.compile(r"\b(\d+) communities listed\b")
OPERATED = re.compile(r"\b(\d+) communities\b(?! listed)")
PAGES = re.compile(r"\bPage \d+ (?:of|/) (\d+)\b")
# Words that announce a change of hands. The sentence is only ever shown to a person.
ANNOUNCES = re.compile(r"\b(welcom|acqui|join|transition|divest|sold|sale of|merge|expand)", re.IGNORECASE)
PERIOD = re.compile(
    r"\b(?:(?:early|late|spring|summer|fall|autumn|winter|q[1-4]) )?(?:20\d\d|this year|last year)\b", re.IGNORECASE
)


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


@dataclass
class Site:
    """One reading of the website."""

    locations: list[Location]
    directory_count: int  # unique locations found in the directory
    directory_stated: int | None  # what the directory says about itself
    operator_stated: int | None  # how many communities the operator says it runs, from another page
    supplemental: list[str] = field(default_factory=list)  # slugs found only outside the directory
    news: list[dict] = field(default_factory=list)  # {source, text, period}
    notes: list[str] = field(default_factory=list)  # worth knowing, but harmless
    problems: list[str] = field(default_factory=list)  # reasons not to trust that an absent location is gone

    @property
    def complete(self) -> bool:
        return not self.problems


def _page(client: httpx.Client, path: str) -> BeautifulSoup:
    try:
        response = net.get(client, path)
        response.raise_for_status()
    except httpx.HTTPError as error:
        raise ScrapeError(f"Could not read {path} ({type(error).__name__})") from error
    return BeautifulSoup(response.text, "html.parser")


def _community_links(soup: BeautifulSoup, selector: str) -> list[str]:
    return [a["href"] for a in soup.select(selector) if COMMUNITY.fullmatch(a["href"])]


def _directory(client: httpx.Client) -> tuple[list[str], int | None]:
    """Return (unique paths, how many the directory says it lists)."""
    found: list[str] = []
    visited: list[str] = []
    stated: set[int] = set()
    numbered: set[int] = set()
    path: str | None = DIRECTORY
    # Follow "Next" rather than counting pages: asking for a page past the end repeats the last one.
    while path and path not in visited:
        visited.append(path)
        soup = _page(client, path)
        text = soup.get_text(" ")
        stated |= {int(n) for n in LISTED.findall(text)}
        numbered |= {int(n) for n in PAGES.findall(text)}
        links = _community_links(soup, ".card h3 a[href]")
        if not links:
            raise ScrapeError(f"{path} lists no communities; has the layout changed?")
        found += links
        path = next((a["href"] for a in soup.select(".pager a[href]") if "Next" in a.get_text()), None)
        if path and not DIRECTORY_PAGE.fullmatch(path):
            raise ScrapeError(f"The next page after {visited[-1]} is not a directory page; has the layout changed?")
        if len(visited) >= LONGEST_DIRECTORY:
            raise ScrapeError(f"The directory did not end after {LONGEST_DIRECTORY} pages")
    if numbered - {len(visited)}:
        raise ScrapeError(f"The directory has {max(numbered)} pages but {len(visited)} were reached")
    if len(stated) > 1:
        raise ScrapeError(f"The directory states different totals on different pages: {sorted(stated)}")
    unique = list(dict.fromkeys(found))
    count = stated.pop() if stated else None
    if count is not None and count != len(unique):
        raise ScrapeError(f"Directory says {count} communities but {len(unique)} were found")
    return unique, count


def _location(client: httpx.Client, path: str) -> Location:
    soup = _page(client, path)
    details = {dt.get_text(strip=True): dt.find_next_sibling("dd") for dt in soup.select("dl.detail dt")}
    heading, address, care = soup.h1, details.get("Address"), details.get("Care Offerings")
    lines = list(address.stripped_strings) if address else []
    place = CITY_LINE.fullmatch(lines[-1]) if len(lines) >= 2 else None
    offerings = tuple(b.get_text(strip=True) for b in care.select(".badge")) if care else ()
    name = heading.get_text(strip=True) if heading else ""
    if not (name and place and offerings and all(offerings)):
        raise ScrapeError(f"{path} is missing a name, address or care offering; has the layout changed?")

    def text(key: str) -> str:
        return details[key].get_text(strip=True) if details.get(key) else ""

    return Location(
        slug=path.rsplit("/", 1)[1],
        name=name,
        street=" ".join(lines[:-1]),
        city=place[1],
        state=place[2],
        zip=place[3],
        care=offerings,
        admin=text("Administrator"),
        phone=text("Phone"),
    )


def _news(soup: BeautifulSoup, source: str) -> list[dict]:
    """Sentences on a page that announce a change of hands, exactly as published."""
    found = {}
    for block in soup.select("p, li, .notice"):
        for sentence in re.split(r"(?<=[.!?])\s+", " ".join(block.get_text(" ").split())):
            text = re.sub(r"\s+([,.!?:;])", r"\1", sentence)
            if ANNOUNCES.search(text):
                period = PERIOD.findall(text)
                found[text] = {"source": source, "text": text, "period": ", ".join(dict.fromkeys(period))}
    return list(found.values())


def fetch_site(client: httpx.Client) -> Site:
    directory, stated = _directory(client)
    paths = list(directory)
    totals: set[int] = set()
    news: list[dict] = []
    for page in SUPPLEMENTAL:
        soup = _page(client, page)
        paths += _community_links(soup, "a[href]")
        totals |= {int(n) for n in OPERATED.findall(" ".join(soup.get_text(" ").split()))}
        news += _news(soup, page)
    unique = list(dict.fromkeys(paths))
    site = Site(
        locations=[],
        directory_count=len(directory),
        directory_stated=stated,
        operator_stated=totals.pop() if len(totals) == 1 else None,
        supplemental=[p.rsplit("/", 1)[1] for p in unique if p not in directory],
        news=news,
    )
    seen: dict[tuple, str] = {}
    for path in unique:
        location = _location(client, path)
        identity = (norm_name(location.name), norm_street(location.street), norm_zip(location.zip))
        if identity in seen:
            site.notes.append(f"{location.name} is published twice, at {seen[identity]} and {path}. Counted once.")
            continue
        seen[identity] = path
        site.locations.append(location)
    if len(totals) > 1:
        site.notes.append("The website states more than one total for its communities, so none was used.")
    return site


def judge(site: Site, before: Site | None, max_drop_percent: float) -> None:
    """Record why this reading can't be trusted to be complete, if it can't. `before` is the last one that could."""
    slugs = {loc.slug for loc in site.locations}
    earlier = {loc.slug for loc in before.locations} if before else set()
    gone = earlier - slugs
    if site.directory_stated is None:
        site.notes.append("The directory does not state how many communities it lists.")
    if site.operator_stated is not None:
        if site.operator_stated != len(slugs):
            site.problems.append(
                f"The website says it has {site.operator_stated} communities, but {len(slugs)} different ones were found."
            )
    elif site.directory_stated is None:
        # Nothing on the website confirms the count, so only an earlier reading can.
        if not before:
            site.problems.append("The website states no total, and there is no earlier reading to compare with.")
        elif gone:
            site.problems.append(f"The website states no total, and {_absent(gone)} since the last complete reading.")
    elif outside := gone & set(before.supplemental if before else []):
        # The directory's own total never covered these, so it can't confirm that they are gone.
        site.problems.append(
            f"The website no longer states a total for all its communities, and {_absent(outside)} "
            "that the directory never listed."
        )
    if earlier and 100 * (len(earlier) - len(slugs)) / len(earlier) > max_drop_percent:
        site.problems.append(
            f"The number of communities fell from {len(earlier)} to {len(slugs)}, "
            f"more than the {max_drop_percent:g}% allowed."
        )


def _absent(slugs: set[str]) -> str:
    return f"{len(slugs)} {'community' if len(slugs) == 1 else 'communities'} dropped out"
