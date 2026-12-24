import pytest

from bellhaven.scrape import ScrapeError, fetch_site, judge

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
        "Bellhaven of Maplewood",
        "210 Orchard Lane",
        "Maplewood",
        "OH",
        "44280",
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
        fetch_site(site(pages))


def test_stops_when_directory_count_is_missing(site, pages):
    pages["/communities"] = "<html><body>We'll be back soon</body></html>"
    with pytest.raises(ScrapeError):
        fetch_site(site(pages))


def test_stops_on_failed_page(site, pages):
    del pages[MAPLEWOOD]
    with pytest.raises(ScrapeError, match="bellhaven-of-maplewood"):
        fetch_site(site(pages))


@pytest.mark.parametrize(
    "old,new",
    [
        ("210 Orchard Lane<br>Maplewood, OH 44280", ""),
        ("Maplewood, OH 44280", "Maplewood"),
        ('<span class="badge">Assisted Living</span>', ""),
    ],
)
def test_stops_when_required_detail_is_missing(site, pages, old, new):
    assert old in pages[MAPLEWOOD]
    pages[MAPLEWOOD] = pages[MAPLEWOOD].replace(old, new)
    with pytest.raises(ScrapeError, match="bellhaven-of-maplewood"):
        fetch_site(site(pages))


def test_ignores_links_that_leave_the_community_pages(site, pages):
    pages["/"] += '<a href="https://evil.test/communities/x">x</a><a href="/communities/../admin">y</a>'
    assert len(fetch_site(site(pages)).locations) == 35


def test_stops_when_the_directory_is_empty(site, pages):
    pages["/communities"] = "<html><body>Page 1 of 1 · 0 communities listed</body></html>"
    with pytest.raises(ScrapeError):
        fetch_site(site(pages))


@pytest.mark.parametrize(
    "old,new",
    [
        ("<h1>Bellhaven of Maplewood</h1>", "<h1></h1>"),
        ('<span class="badge">Assisted Living</span>', '<span class="badge"> </span>'),
    ],
)
def test_stops_when_required_detail_is_blank(site, pages, old, new):
    assert old in pages[MAPLEWOOD]
    pages[MAPLEWOOD] = pages[MAPLEWOOD].replace(old, new)
    with pytest.raises(ScrapeError, match="bellhaven-of-maplewood"):
        fetch_site(site(pages))


def test_adds_up_with_what_the_website_says_about_itself(reading):
    judge(reading, None, 10)
    assert (reading.directory_stated, reading.operator_stated, len(reading.locations)) == (34, 35, 35)
    assert reading.supplemental == ["bellhaven-meadows-of-findlay"] and reading.complete


def test_collects_announcements_word_for_word(reading):
    by_source = {n["source"]: n for n in reading.news}
    assert "Cedar Trail" in by_source["/about"]["text"] and by_source["/about"]["period"] == "2025, 2026"
    assert by_source["/"]["period"].lower() == "this year"


def test_a_missing_total_is_accepted_only_if_an_earlier_reading_confirms_it(site, pages, reading):
    for path in ("/communities", "/communities?page=2", "/communities?page=3"):
        pages[path] = pages[path].replace("34 communities listed", "")
    pages["/"] = pages["/"].replace("35 communities", "many communities")
    first = fetch_site(site(pages))
    judge(first, None, 10)
    assert not first.complete, "nothing confirms the count"
    later = fetch_site(site(pages))
    judge(later, reading, 10)
    assert later.complete and later.notes


def test_a_big_drop_is_not_believed(reading):
    import copy

    fewer = copy.deepcopy(reading)
    fewer.locations, fewer.operator_stated = fewer.locations[:30], 30
    judge(fewer, reading, 10)
    assert "fell from 35 to 30" in fewer.problems[0]
    fewer.problems.clear()
    judge(fewer, reading, 20)
    assert fewer.complete


def test_an_announcement_that_disappears_is_not_a_closure(site, pages, reading):
    pages["/"] = "<p>Welcome.</p>"
    later = fetch_site(site(pages))
    judge(later, reading, 10)
    assert "never listed" in later.problems[0]


@pytest.mark.parametrize(
    "old,new,message",
    [
        ("Page 1 of 3", "Page 1 of 4", "4 pages but 3"),
        ("34 communities listed", "33 communities listed", "different totals"),
    ],
)
def test_stops_when_the_directory_contradicts_itself(site, pages, old, new, message):
    pages["/communities"] = pages["/communities"].replace(old, new)
    with pytest.raises(ScrapeError, match=message):
        fetch_site(site(pages))


def test_a_community_published_twice_counts_once(site, pages):
    pages["/"] += '<a href="/communities/copy">x</a>'
    pages["/communities/copy"] = pages[MAPLEWOOD]
    reading = fetch_site(site(pages))
    assert len(reading.locations) == 35 and "published twice" in reading.notes[0]


def test_a_suite_line_belongs_to_the_street(site, pages):
    pages[MAPLEWOOD] = pages[MAPLEWOOD].replace("210 Orchard Lane<br>", "210 Orchard Lane<br>Suite 4<br>")
    assert by_slug(fetch_site(site(pages)).locations)["bellhaven-of-maplewood"].street == "210 Orchard Lane Suite 4"
