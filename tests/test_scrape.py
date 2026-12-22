import pytest

from bellhaven.scrape import ScrapeError, fetch_locations

MAPLEWOOD = "/communities/bellhaven-of-maplewood"


def by_slug(locations):
    return {loc.slug: loc for loc in locations}


def test_finds_all_35_including_homepage_only_location(locations):
    slugs = [loc.slug for loc in locations]
    assert len(slugs) == len(set(slugs)) == 35
    assert "bellhaven-meadows-of-findlay" in slugs


def test_parses_detail(locations):
    loc = by_slug(locations)["bellhaven-of-maplewood"]
    assert (loc.name, loc.street, loc.city, loc.state, loc.zip) == (
        "Bellhaven of Maplewood", "210 Orchard Lane", "Maplewood", "OH", "44280",
    )
    assert loc.care == ("Assisted Living",)
    assert (loc.admin, loc.phone) == ("Nadia Duval", "(614) 250-9447")


def test_multiple_care_types(locations):
    assert by_slug(locations)["bellhaven-shores-of-erie"].care == ("Assisted Living", "Memory Support")


def test_decodes_html_entities_in_names(locations):
    loc = by_slug(locations)["bellhaven-rehabilitation-nursing-of-grove-city"]
    assert loc.name == "Bellhaven Rehabilitation & Nursing of Grove City"


def test_stops_when_directory_count_does_not_match(site, pages):
    pages["/communities"] = pages["/communities"].replace('<h3><a href="/communities/bellhaven-of-saline">', "<h3><a>")
    with pytest.raises(ScrapeError, match="34.*33"):
        fetch_locations(site(pages))


def test_stops_when_directory_count_is_missing(site, pages):
    pages["/communities"] = "<html><body>We'll be back soon</body></html>"
    with pytest.raises(ScrapeError):
        fetch_locations(site(pages))


def test_stops_on_failed_page(site, pages):
    del pages[MAPLEWOOD]
    with pytest.raises(ScrapeError, match="bellhaven-of-maplewood"):
        fetch_locations(site(pages))


@pytest.mark.parametrize("old,new", [
    ("210 Orchard Lane<br>Maplewood, OH 44280", ""),
    ("Maplewood, OH 44280", "Maplewood"),
    ('<span class="badge">Assisted Living</span>', ""),
])
def test_stops_when_required_detail_is_missing(site, pages, old, new):
    assert old in pages[MAPLEWOOD]
    pages[MAPLEWOOD] = pages[MAPLEWOOD].replace(old, new)
    with pytest.raises(ScrapeError, match="bellhaven-of-maplewood"):
        fetch_locations(site(pages))


def test_ignores_links_that_leave_the_community_pages(site, pages):
    pages["/"] += '<a href="https://evil.test/communities/x">x</a><a href="/communities/../admin">y</a>'
    assert len(fetch_locations(site(pages))) == 35


def test_stops_when_the_directory_is_empty(site, pages):
    pages["/communities"] = "<html><body>Page 1 of 1 · 0 communities listed</body></html>"
    with pytest.raises(ScrapeError):
        fetch_locations(site(pages))


@pytest.mark.parametrize("old,new", [
    ("<h1>Bellhaven of Maplewood</h1>", "<h1></h1>"),
    ('<span class="badge">Assisted Living</span>', '<span class="badge"> </span>'),
])
def test_stops_when_required_detail_is_blank(site, pages, old, new):
    assert old in pages[MAPLEWOOD]
    pages[MAPLEWOOD] = pages[MAPLEWOOD].replace(old, new)
    with pytest.raises(ScrapeError, match="bellhaven-of-maplewood"):
        fetch_locations(site(pages))
