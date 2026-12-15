import json
import re
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "WrestlingCalendarBot/1.0 (personal hobby calendar)"
}

EVENTS_FILE = Path("data/events.json")
PAST_EVENT_RETENTION_DAYS = 7
MAX_RESCHEDULE_MATCH_DAYS = 180
CALENDAR_TIMEZONE = ZoneInfo("America/New_York")

CALENDAR_FIELDS = (
    "name",
    "date",
    "venue",
    "city",
    "network",
    "promotion",
)


def calendar_today():
    return datetime.now(CALENDAR_TIMEZONE).date()


def clean_text(text):
    text = re.sub(r"\[\s*\d+\s*\]", "", str(text))
    text = " ".join(text.split()).strip()
    text = re.sub(r"\s+([,.;:])", r"\1", text)
    return text


def normalize_text(text):
    normalized = unicodedata.normalize("NFKD", str(text))
    normalized = "".join(
        character
        for character in normalized
        if not unicodedata.combining(character)
    )
    return clean_text(normalized).casefold()


def slugify(value):
    normalized = unicodedata.normalize("NFKD", str(value))
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    return slug or "unknown"


def parse_date(date_text, year=None):
    cleaned = clean_text(date_text)

    if year is not None:
        cleaned = re.sub(r",?\s+\d{4}$", "", cleaned).strip()
        parsed = datetime.strptime(
            f"{cleaned} {year}",
            "%B %d %Y",
        )
        return parsed.strftime("%Y-%m-%d")

    for date_format in (
        "%B %d, %Y",
        "%B %d %Y",
        "%b %d, %Y",
        "%b %d %Y",
    ):
        try:
            parsed = datetime.strptime(cleaned, date_format)
            return parsed.strftime("%Y-%m-%d")
        except ValueError:
            pass

    today = calendar_today()
    parsed = datetime.strptime(
        f"{cleaned} {today.year}",
        "%B %d %Y",
    )

    # When a source omits the year, roll into the next year only
    # for dates far behind the current date. This handles January
    # events listed late in the year without turning a stale recent
    # row into a future event.
    if parsed.date() < today - timedelta(days=180):
        parsed = parsed.replace(year=today.year + 1)

    return parsed.strftime("%Y-%m-%d")


def extract_month_day(date_text):
    match = re.match(
        r"^(January|February|March|April|May|June|July|August|"
        r"September|October|November|December)\s+\d{1,2}\b",
        clean_text(date_text),
    )

    return match.group(0) if match else None


def parse_complete_date(date_text, year=None):
    """Return YYYY-MM-DD only when a complete month-and-day is present."""
    cleaned = clean_text(date_text)
    normalized = normalize_text(cleaned)

    if normalized in {"", "tba", "tbd", "to be announced"}:
        return None

    # Do not guess a single day from a date range.
    if re.search(r"\d\s*[–—-]\s*\d", cleaned):
        return None

    if re.search(r"\b(?:and|to)\s+\d{1,2}\b", cleaned, re.I):
        return None

    month_day = extract_month_day(cleaned)

    if month_day is None:
        return None

    try:
        if year is not None:
            return parse_date(month_day, year=year)

        if re.search(r"\b\d{4}\b", cleaned):
            return parse_date(cleaned)

        return parse_date(month_day)
    except ValueError:
        return None


def parse_air_date_override(date_text, year=None):
    """
    Return an explicit air date when the source date cell says an event
    "will air" on a different date. Otherwise return None.

    Example:
        "September 26 (will air September 30)" -> 2026-09-30

    The physical event date remains available separately for source
    classification; this function controls only the date emitted to the
    viewer-facing calendar.
    """
    cleaned = clean_text(date_text)

    match = re.search(
        r"\bwill\s+air\s+"
        r"((?:January|February|March|April|May|June|July|August|"
        r"September|October|November|December)\s+\d{1,2}"
        r"(?:,?\s+\d{4})?)\b",
        cleaned,
        re.I,
    )

    if not match:
        return None

    air_text = clean_text(match.group(1))

    try:
        if re.search(r"\b\d{4}\b", air_text):
            return parse_date(air_text)

        if year is not None:
            return parse_date(air_text, year=year)

        return parse_date(air_text)
    except ValueError:
        return None


def event_key(event):
    return (
        event.get("promotion", ""),
        event.get("name", ""),
        event.get("date", ""),
    )


def name_key(event):
    return (
        event.get("promotion", ""),
        normalize_text(event.get("name", "")),
    )


def load_previous_events():
    if not EVENTS_FILE.exists():
        return []

    try:
        with EVENTS_FILE.open("r", encoding="utf-8") as file:
            data = json.load(file)

        if isinstance(data, list):
            return data

    except (json.JSONDecodeError, OSError) as error:
        print(f"Could not load previous events: {error}")

    return []


def fetch_wikipedia_response(url, **kwargs):
    """Retry only temporary Wikipedia HTTP failures; never publish bad data."""
    for attempt in range(3):
        response = requests.get(
            url,
            headers=HEADERS,
            timeout=30,
            **kwargs,
        )
        status = response.status_code
        if (status == 429 or 500 <= status < 600) and attempt < 2:
            delay = 2 ** attempt
            print(f"Wikipedia HTTP {status}; retrying in {delay}s")
            time.sleep(delay)
            continue

        response.raise_for_status()
        return response


def fetch_soup(url):
    response = fetch_wikipedia_response(url)

    soup = BeautifulSoup(response.text, "html.parser")

    if soup.title is None or not soup.find("table"):
        raise RuntimeError(f"Unexpected page structure at {url}")

    return soup


def find_heading(soup, text_fragment, levels=("h2", "h3")):
    wanted = normalize_text(text_fragment)

    for heading in soup.find_all(list(levels)):
        heading_text = normalize_text(
            heading.get_text(" ", strip=True)
        )

        if wanted in heading_text:
            return heading

    return None


def find_table_in_section(heading, required_words=()):
    if heading is None:
        return None

    element = heading.find_next()

    while element:
        if element.name == "h2":
            return None

        if element.name == "table":
            table_text = normalize_text(
                element.get_text(" ", strip=True)
            )

            if all(word in table_text for word in required_words):
                return element

        element = element.find_next()

    return None


def find_table_before_next_heading(heading):
    element = heading.find_next()

    while element:
        if element.name in ("h2", "h3"):
            return None

        if element.name == "table":
            return element

        element = element.find_next()

    return None


def find_tables_in_section(heading, required_words=()):
    """Return every matching table below a heading, with its year heading."""
    if heading is None:
        return []

    heading_level = int(heading.name[1])
    current_year = None
    tables = []

    for element in heading.find_all_next(
        ["h2", "h3", "h4", "h5", "h6", "table"]
    ):
        if element.name.startswith("h"):
            level = int(element.name[1])

            if level <= heading_level:
                break

            heading_text = clean_text(
                element.get_text(" ", strip=True)
            )
            year_match = re.fullmatch(r"(20\d{2})", heading_text)

            if year_match:
                current_year = int(year_match.group(1))

            continue

        header_row = element.find("tr")

        if header_row is None:
            continue

        header_text = normalize_text(
            header_row.get_text(" ", strip=True)
        )

        if all(word in header_text for word in required_words):
            tables.append((current_year, element))

    return tables


def find_column_index(headers, *labels):
    normalized_headers = [normalize_text(value) for value in headers]
    normalized_labels = [normalize_text(label) for label in labels]

    for label in normalized_labels:
        for index, header in enumerate(normalized_headers):
            if header == label:
                return index

    for label in normalized_labels:
        for index, header in enumerate(normalized_headers):
            if label in header:
                return index

    return None


def row_value(row, index):
    if index is None or index >= len(row):
        return ""

    return clean_text(row[index])


def row_background_color(row_tag):
    """Return a normalized background color found anywhere in a table row."""
    if row_tag is None:
        return ""

    # Wikipedia may move legacy bgcolor/style information around when
    # converting wikitext to rendered HTML. Search the serialized row
    # first so we do not depend on the color living on one exact element.
    row_html = str(row_tag).lower()

    if "b9e2c9" in row_html:
        return "#b9e2c9"

    if "ffff80" in row_html:
        return "#ffff80"

    elements = [row_tag]
    elements.extend(
        row_tag.find_all(
            ["th", "td"],
            recursive=False,
        )
    )

    for element in elements:
        bgcolor = clean_text(
            element.get("bgcolor", "")
        ).lower()

        if bgcolor:
            if (
                not bgcolor.startswith("#")
                and re.fullmatch(
                    r"[0-9a-f]{6}",
                    bgcolor,
                )
            ):
                bgcolor = f"#{bgcolor}"

            return bgcolor

        style = str(element.get("style", ""))

        match = re.search(
            r"(?:background|background-color)\s*:\s*"
            r"(#[0-9a-fA-F]{3,8}|[a-zA-Z]+)",
            style,
            re.I,
        )

        if match:
            return match.group(1).lower()

    return ""


def fetch_wikitext(page_title):
    response = fetch_wikipedia_response(
        "https://en.wikipedia.org/w/api.php",
        params={
            "action": "query",
            "prop": "revisions",
            "rvprop": "content",
            "rvslots": "main",
            "format": "json",
            "formatversion": "2",
            "titles": page_title,
        },
    )
    data = response.json()

    try:
        pages = data["query"]["pages"]
        page = pages[0]
        revision = page["revisions"][0]
        main_slot = revision["slots"]["main"]
        content = (
            main_slot.get("content")
            or main_slot.get("*")
        )
    except (KeyError, IndexError, TypeError):
        content = None

    if not isinstance(content, str) or not content.strip():
        raise RuntimeError(
            f"Could not retrieve raw wikitext for {page_title}."
        )

    return content


def wikitext_cell_text(line):
    value = str(line).lstrip("|").strip()

    # Remove common table-cell attributes before the actual cell value.
    attribute_pattern = re.compile(
        r"^(?:(?:rowspan|colspan|style|class|scope|align|bgcolor)"
        r"\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^|]+)\s*)+\|\s*(.*)$",
        re.I,
    )
    match = attribute_pattern.match(value)

    if match:
        value = match.group(1).strip()

    value = re.sub(
        r"<ref\b[^>]*>.*?</ref>",
        "",
        value,
        flags=re.I | re.S,
    )
    value = re.sub(
        r"<ref\b[^>]*/\s*>",
        "",
        value,
        flags=re.I,
    )

    # Convert wiki links to their displayed text.
    value = re.sub(
        r"\[\[([^\[\]|]+)\|([^\[\]]+)\]\]",
        r"\2",
        value,
    )
    value = re.sub(
        r"\[\[([^\[\]]+)\]\]",
        r"\1",
        value,
    )

    # Remove simple formatting/templates that are not part of event names.
    previous = None

    while previous != value:
        previous = value
        value = re.sub(r"\{\{[^{}]*\}\}", "", value)

    value = re.sub(r"<[^>]+>", "", value)
    value = value.replace("''", "")

    return clean_text(value)


def parse_wikitext_cell(line):
    """Return cleaned cell text plus an optional rowspan count."""
    raw = str(line).strip()

    if not raw.startswith("|"):
        return "", 1

    raw = raw[1:].strip()
    rowspan = 1

    rowspan_match = re.match(
        r'rowspan\s*=\s*"?(\d+)"?\s*\|\s*(.*)$',
        raw,
        re.I,
    )

    if rowspan_match:
        rowspan = int(rowspan_match.group(1))
        raw = rowspan_match.group(2).strip()
    else:
        attribute_match = re.match(
            r'(?:(?:style|class|scope|align|bgcolor|colspan)'
            r'\s*=\s*(?:"[^"]*"|\'[^\']*\'|[^|]+)\s*)+\|\s*(.*)$',
            raw,
            re.I,
        )

        if attribute_match:
            raw = attribute_match.group(1).strip()

    raw = re.sub(
        r"<ref\b[^>]*>.*?</ref>",
        "",
        raw,
        flags=re.I | re.S,
    )
    raw = re.sub(
        r"<ref\b[^>]*/\s*>",
        "",
        raw,
        flags=re.I,
    )

    raw = re.sub(
        r"\[\[([^\[\]|]+)\|([^\[\]]+)\]\]",
        r"\2",
        raw,
    )
    raw = re.sub(
        r"\[\[([^\[\]]+)\]\]",
        r"\1",
        raw,
    )

    previous = None

    while previous != raw:
        previous = raw
        raw = re.sub(r"\{\{[^{}]*\}\}", "", raw)

    raw = re.sub(r"<[^>]+>", "", raw)
    raw = raw.replace("''", "")

    return clean_text(raw), rowspan


def wwe_upcoming_classifications():
    """Map (normalized event name, YYYY-MM-DD) to WWE/NXT/WWE/AAA."""
    page_title = "List of WWE pay-per-view and livestreaming supercards"
    source = fetch_wikitext(page_title)

    start_marker = "==Upcoming event schedule=="
    end_marker = "==Number of events by year=="

    if start_marker not in source or end_marker not in source:
        raise RuntimeError(
            "WWE/NXT: raw upcoming schedule section not found."
        )

    upcoming = source.split(start_marker, 1)[1].split(
        end_marker,
        1,
    )[0]

    # Pull only the actual Upcoming_events_YYYY tables, not the color-key tables.
    table_pattern = re.compile(
        r'\{\|[^\n]*id="Upcoming_events_(20\d{2})"[^\n]*\n'
        r'(.*?)\n\|\}',
        re.S,
    )

    classifications = {}
    table_count = 0

    for match in table_pattern.finditer(upcoming):
        year = int(match.group(1))
        table_body = match.group(2)
        table_count += 1

        # Each data row starts with a "|-" marker. Keep the marker so its
        # green/yellow classification travels with the row.
        row_parts = re.split(
            r"(?m)^\|-(.*?)\n",
            table_body,
        )

        carried_event_name = ""
        carried_event_rows = 0

        for index in range(1, len(row_parts), 2):
            marker = row_parts[index].lower()
            body = row_parts[index + 1]

            # Header rows begin with ! cells and are ignored.
            cell_lines = [
                line
                for line in body.splitlines()
                if line.startswith("|")
                and not line.startswith("|-")
                and not line.startswith("|}")
            ]

            if not cell_lines:
                continue

            date_text, _ = parse_wikitext_cell(cell_lines[0])
            event_date = parse_complete_date(
                date_text,
                year=year,
            )

            if event_date is None:
                continue

            if carried_event_rows > 0:
                event_name = carried_event_name
                carried_event_rows -= 1
            else:
                if len(cell_lines) < 2:
                    continue

                event_name, rowspan = parse_wikitext_cell(
                    cell_lines[1]
                )

                if not event_name:
                    continue

                if rowspan > 1:
                    carried_event_name = event_name
                    carried_event_rows = rowspan - 1

            if "b9e2c9" in marker:
                promotion = "WWE/AAA"
            elif "ffff80" in marker:
                promotion = "NXT"
            else:
                promotion = "WWE"

            classifications[
                (
                    normalize_text(event_name),
                    event_date,
                )
            ] = promotion

    if table_count == 0:
        raise RuntimeError(
            "WWE/NXT: raw upcoming event tables were not found."
        )

    if not classifications:
        raise RuntimeError(
            "WWE/NXT: raw upcoming event tables produced no dated events."
        )

    counts = {
        "WWE": 0,
        "NXT": 0,
        "WWE/AAA": 0,
    }

    for promotion in classifications.values():
        counts[promotion] = counts.get(promotion, 0) + 1

    print(
        "WWE raw classification: "
        f"{counts.get('WWE/AAA', 0)} WWE/AAA, "
        f"{counts.get('NXT', 0)} NXT, "
        f"{counts.get('WWE', 0)} WWE rows"
    )

    return classifications


def require_columns(source_name, table, required):
    rows = expand_table_rows(table)

    if not rows:
        raise RuntimeError(f"{source_name}: schedule table has no rows.")

    headers = rows[0]
    indexes = {}

    for field, labels in required.items():
        index = find_column_index(headers, *labels)

        if index is None:
            raise RuntimeError(
                f"{source_name}: required column '{field}' not found."
            )

        indexes[field] = index

    return indexes, rows[1:]


def expand_table_rows(table):
    expanded_rows = []
    pending_rowspans = {}

    for row in table.find_all("tr"):
        cells = row.find_all(["th", "td"], recursive=False)
        expanded = []
        previous_rowspans = pending_rowspans
        pending_rowspans = {}
        column_index = 0
        cell_index = 0

        while cell_index < len(cells) or previous_rowspans:
            if column_index in previous_rowspans:
                value, rows_remaining = previous_rowspans.pop(
                    column_index
                )
                expanded.append(value)

                if rows_remaining > 1:
                    pending_rowspans[column_index] = (
                        value,
                        rows_remaining - 1,
                    )

                column_index += 1
                continue

            if cell_index < len(cells):
                cell = cells[cell_index]
                value = clean_text(
                    cell.get_text(" ", strip=True)
                )

                try:
                    rowspan = int(cell.get("rowspan", 1))
                    colspan = int(cell.get("colspan", 1))
                except (TypeError, ValueError):
                    rowspan = 1
                    colspan = 1

                for _ in range(colspan):
                    expanded.append(value)

                    if rowspan > 1:
                        pending_rowspans[column_index] = (
                            value,
                            rowspan - 1,
                        )

                    column_index += 1

                cell_index += 1
                continue

            next_column = min(previous_rowspans)

            while column_index < next_column:
                expanded.append("")
                column_index += 1

        expanded_rows.append(expanded)

    return expanded_rows


def legacy_uid_for_event(event):
    promotion = slugify(event.get("promotion", "wrestling"))
    name = slugify(event.get("name", "event"))
    # For an explicitly delayed broadcast, anchor identity to the physical
    # source date. That keeps the UID stable when the viewer-facing date moves
    # to the later air date, including if Wikipedia has already moved the row
    # from Upcoming to Past events.
    identity_date = event.get("_source_date") or event.get("date", "unknown-date")
    event_date = slugify(identity_date)

    if name == promotion or name.startswith(f"{promotion}-"):
        identity = name
    else:
        identity = f"{promotion}-{name}"

    return (
        f"wrestling-{identity}-{event_date}"
        "@mmalinconico.github.io"
    )


def calendar_data_changed(current_event, previous_event):
    return any(
        current_event.get(field, "")
        != previous_event.get(field, "")
        for field in CALENDAR_FIELDS
    )


def parse_stored_date(event):
    try:
        return datetime.strptime(
            event.get("date", ""),
            "%Y-%m-%d",
        ).date()
    except (TypeError, ValueError):
        return None


def assign_stable_metadata(events, previous_events):
    timestamp = datetime.now(timezone.utc).strftime(
        "%Y%m%dT%H%M%SZ"
    )
    claimed = set()

    def available_candidates(predicate):
        return [
            previous
            for previous in previous_events
            if id(previous) not in claimed and predicate(previous)
        ]

    for event in events:
        matched = None

        exact_candidates = available_candidates(
            lambda previous: event_key(previous) == event_key(event)
        )

        if exact_candidates:
            matched = exact_candidates[0]

        if matched is None:
            current_date = parse_stored_date(event)
            same_name_candidates = available_candidates(
                lambda previous: name_key(previous) == name_key(event)
            )

            dated_candidates = []

            for previous in same_name_candidates:
                previous_date = parse_stored_date(previous)

                if current_date is None or previous_date is None:
                    continue

                difference = abs((previous_date - current_date).days)

                if difference <= MAX_RESCHEDULE_MATCH_DAYS:
                    dated_candidates.append((difference, previous))

            if dated_candidates:
                dated_candidates.sort(key=lambda item: item[0])
                matched = dated_candidates[0][1]

        if matched is None:
            # Allow a one-time promotion reclassification without changing
            # the calendar UID, as long as the event name and date uniquely
            # identify the same previously stored event.
            reclassified_candidates = available_candidates(
                lambda previous: (
                    normalize_text(previous.get("name", ""))
                    == normalize_text(event.get("name", ""))
                    and previous.get("date") == event.get("date")
                )
            )

            if len(reclassified_candidates) == 1:
                matched = reclassified_candidates[0]

        if matched is None:
            renamed_candidates = available_candidates(
                lambda previous: matching_snme_rename(previous, event)
            )
            if len(renamed_candidates) == 1:
                matched = renamed_candidates[0]

        if matched is None:
            same_date_candidates = available_candidates(
                lambda previous: (
                    previous.get("promotion") == event.get("promotion")
                    and previous.get("date") == event.get("date")
                )
            )

            if len(same_date_candidates) == 1:
                matched = same_date_candidates[0]

        if matched is not None:
            claimed.add(id(matched))
            event["uid"] = (
                matched.get("uid")
                or legacy_uid_for_event(matched)
            )

            if (
                matched.get("dtstamp")
                and not calendar_data_changed(event, matched)
            ):
                event["dtstamp"] = matched["dtstamp"]
            else:
                event["dtstamp"] = timestamp
        else:
            event["uid"] = legacy_uid_for_event(event)
            event["dtstamp"] = timestamp


def validate_source(
    source_name,
    structure_found,
    parsed_events,
    previous_events,
    promotions,
):
    if not structure_found:
        raise RuntimeError(
            f"{source_name}: expected schedule section/table not found. "
            "Aborting without replacing the calendar data."
        )

    today = calendar_today()
    previous_future = [
        event
        for event in previous_events
        if event.get("promotion") in promotions
        and (parse_stored_date(event) or date.min) >= today
    ]
    parsed_future = [
        event
        for event in parsed_events
        if (parse_stored_date(event) or date.min) >= today
    ]

    if previous_future and not parsed_future:
        raise RuntimeError(
            f"{source_name}: parsed no future events while "
            f"{len(previous_future)} future events were previously stored. "
            "Aborting to prevent an accidental wipe."
        )


def scrape_wwe(previous_events):
    url = (
        "https://en.wikipedia.org/wiki/"
        "List_of_WWE_pay-per-view_and_livestreaming_supercards"
    )
    soup = fetch_soup(url)
    raw_classifications = wwe_upcoming_classifications()
    heading = find_heading(soup, "Upcoming event schedule")
    tables = find_tables_in_section(
        heading,
        required_words=("date", "event", "venue"),
    )
    parsed_events = []

    for year, table in tables:
        indexes, rows = require_columns(
            "WWE/NXT",
            table,
            {
                "date": ("date",),
                "event": ("event",),
                "venue": ("venue",),
                "city": ("location", "city"),
            },
        )
        expanded_rows = expand_table_rows(table)
        notes_index = find_column_index(
            expanded_rows[0],
            "notes",
        )
        raw_rows = table.find_all("tr")[1:]
        table_events = []

        if len(raw_rows) != len(rows):
            raise RuntimeError(
                "WWE/NXT: expanded row count does not match raw row count."
            )

        for row, raw_row in zip(rows, raw_rows):
            date_text = row_value(row, indexes["date"])
            event_name = row_value(row, indexes["event"])
            venue = row_value(row, indexes["venue"])
            city = row_value(row, indexes["city"])
            notes = row_value(row, notes_index)

            if not event_name:
                continue

            source_event_date = parse_complete_date(date_text, year=year)

            # Skip TBA, month-only, date-range, and malformed rows.
            if source_event_date is None:
                continue

            # This calendar is viewer-facing: when Wikipedia explicitly says
            # an event "will air" on a different date, use that air date in
            # the calendar. Keep source_event_date for raw row/color lookup,
            # because Wikipedia classifies the physical event row by that date.
            event_date = (
                parse_air_date_override(date_text, year=year)
                or source_event_date
            )

            background_color = row_background_color(raw_row)

            # Wikipedia's schedule legend marks:
            #   yellow (#FFFF80) = NXT-branded
            #   green  (#B9E2C9) = co-produced with AAA
            # Prefer that explicit source metadata. Keep the existing
            # NXT name checks only as a fallback if Wikipedia changes
            # its row styling.
            normalized_event_name = normalize_text(event_name)

            raw_promotion = raw_classifications.get(
                (
                    normalized_event_name,
                    source_event_date,
                )
            )

            if (
                raw_promotion == "WWE/AAA"
                or background_color == "#b9e2c9"
            ):
                promotion = "WWE/AAA"
                network = "YouTube"
            elif (
                raw_promotion == "NXT"
                or background_color == "#ffff80"
                or normalized_event_name.startswith("nxt")
                or "great american bash" in normalized_event_name
            ):
                promotion = "NXT"
                network = "The CW"
            else:
                promotion = "WWE"

                if "main event" in normalized_event_name:
                    network = "Peacock"
                else:
                    network = "ESPN"

            if event_date != source_event_date:
                print(
                    "WWE air-date override: "
                    f"{event_name}: {source_event_date} -> {event_date}"
                )

            table_events.append({
                "name": event_name,
                "date": event_date,
                "venue": venue,
                "city": city,
                "network": network,
                "promotion": promotion,
                # Keep the physical/source date internally when an explicit
                # air-date override moves the viewer-facing calendar date.
                # This lets duplicate suppression and recent-past retention
                # recognize that both dates describe the same event.
                "_source_date": source_event_date,
                "two_part": "two-part event" in normalize_text(notes),
            })

        grouped_events = {}

        for event in table_events:
            if event["two_part"]:
                # Two-part events can take place in different venues/cities.
                # Group them by promotion + event name so both dated rows
                # are kept together and can become Night 1 / Night 2.
                group_key = (
                    event["promotion"],
                    normalize_text(event["name"]),
                    "two-part-event",
                )
            else:
                group_key = (
                    event["promotion"],
                    normalize_text(event["name"]),
                    normalize_text(event["venue"]),
                    normalize_text(event["city"]),
                )

            grouped_events.setdefault(group_key, []).append(event)

        for group in grouped_events.values():
            is_two_part = any(event["two_part"] for event in group)
            unique_dates = {}

            for event in group:
                unique_dates[event["date"]] = event

            ordered = [
                unique_dates[event_date]
                for event_date in sorted(unique_dates)
            ]

            # A two-part event is published only after at least two
            # complete dates are available. This prevents guessing.
            if is_two_part and len(ordered) < 2:
                continue

            for number, event in enumerate(ordered, start=1):
                clean_event = {
                    key: value
                    for key, value in event.items()
                    if key != "two_part"
                }

                if is_two_part:
                    clean_event["name"] = (
                        f"{clean_event['name']} Night {number}"
                    )

                parsed_events.append(clean_event)

    # Once a physically held event occurs, Wikipedia can move its row from
    # Upcoming event schedule to Past events even when the broadcast is still
    # in the future. Recover only rows that explicitly say "will air ..." and
    # whose air date has not yet passed. This keeps the calendar viewer-facing
    # without retaining unrelated events that were genuinely removed.
    past_heading = find_heading(
        soup,
        "Past events",
        levels=("h2",),
    )
    past_tables = find_tables_in_section(
        past_heading,
        required_words=("date", "event", "venue"),
    )
    today = calendar_today()
    delayed_air_count = 0

    for year, table in past_tables:
        if year is None or year < today.year - 1:
            continue

        indexes, rows = require_columns(
            "WWE/NXT past events",
            table,
            {
                "date": ("date",),
                "event": ("event",),
                "venue": ("venue",),
                "city": ("location", "city"),
            },
        )
        expanded_rows = expand_table_rows(table)
        notes_index = find_column_index(
            expanded_rows[0],
            "notes",
        )
        raw_rows = table.find_all("tr")[1:]

        if len(raw_rows) != len(rows):
            raise RuntimeError(
                "WWE/NXT past events: expanded row count does not "
                "match raw row count."
            )

        for row, raw_row in zip(rows, raw_rows):
            date_text = row_value(row, indexes["date"])
            event_name = row_value(row, indexes["event"])

            if not event_name:
                continue

            source_event_date = parse_complete_date(
                date_text,
                year=year,
            )
            event_date = parse_air_date_override(
                date_text,
                year=year,
            )

            if source_event_date is None or event_date is None:
                continue

            parsed_air_date = datetime.strptime(
                event_date,
                "%Y-%m-%d",
            ).date()

            if parsed_air_date < today:
                continue

            normalized_event_name = normalize_text(event_name)
            background_color = row_background_color(raw_row)
            notes = row_value(row, notes_index)

            # Prefer explicit rendered row color. If Wikipedia's rendered
            # styling no longer carries the classification, reuse a matching
            # previously stored event. As a final source-based fallback, a
            # YouTube-exclusive delayed event is treated as WWE/AAA because
            # those co-produced rows use YouTube in this schedule.
            if background_color == "#b9e2c9":
                promotion = "WWE/AAA"
                network = "YouTube"
            elif background_color == "#ffff80":
                promotion = "NXT"
                network = "The CW"
            else:
                previous_match = next(
                    (
                        previous
                        for previous in previous_events
                        if normalize_text(previous.get("name", ""))
                        == normalized_event_name
                        and (
                            previous.get("date") == event_date
                            or previous.get("uid", "").endswith(
                                f"-{source_event_date}@mmalinconico.github.io"
                            )
                        )
                    ),
                    None,
                )

                if previous_match is not None:
                    promotion = previous_match.get("promotion", "WWE")
                    network = previous_match.get("network", "ESPN")
                elif "youtube" in normalize_text(notes):
                    promotion = "WWE/AAA"
                    network = "YouTube"
                elif (
                    normalized_event_name.startswith("nxt")
                    or "great american bash" in normalized_event_name
                ):
                    promotion = "NXT"
                    network = "The CW"
                else:
                    promotion = "WWE"
                    network = (
                        "Peacock"
                        if "main event" in normalized_event_name
                        else "ESPN"
                    )

            delayed_event = {
                "name": event_name,
                "date": event_date,
                "venue": row_value(row, indexes["venue"]),
                "city": row_value(row, indexes["city"]),
                "network": network,
                "promotion": promotion,
                "_source_date": source_event_date,
            }

            if event_key(delayed_event) not in {
                event_key(event) for event in parsed_events
            }:
                parsed_events.append(delayed_event)
                delayed_air_count += 1
                print(
                    "WWE delayed-air recovery: "
                    f"{event_name}: {source_event_date} -> {event_date}"
                )

    if delayed_air_count:
        print(
            f"Recovered {delayed_air_count} WWE event(s) from Past events "
            "with a future explicit air date"
        )

    validate_source(
        "WWE/NXT",
        bool(tables),
        parsed_events,
        previous_events,
        {"WWE", "NXT", "WWE/AAA"},
    )
    return parsed_events


def scrape_aaa(previous_events):
    url = (
        "https://en.wikipedia.org/wiki/"
        "List_of_major_Lucha_Libre_AAA_Worldwide_events"
    )
    soup = fetch_soup(url)
    heading = find_heading(
        soup,
        "Upcoming event schedule",
        levels=("h2",),
    )
    parsed_rows = []
    year_table_count = 0

    if heading is not None:
        for year_heading in heading.find_all_next(["h2", "h3"]):
            if year_heading is heading:
                continue

            if year_heading.name == "h2":
                break

            year_text = clean_text(
                year_heading.get_text(" ", strip=True)
            )

            if not re.fullmatch(r"\d{4}", year_text):
                continue

            year = int(year_text)
            table = find_table_before_next_heading(year_heading)

            if table is None:
                continue

            year_table_count += 1

            for cells in expand_table_rows(table)[1:]:
                if len(cells) < 4:
                    continue

                date_text = cells[0]
                event_name = cells[1]
                city = cells[2]
                venue = cells[3]

                event_date = parse_complete_date(
                    date_text,
                    year=year,
                )

                # Never guess incomplete dates.
                if event_date is None:
                    continue

                parsed_date = datetime.strptime(
                    event_date,
                    "%Y-%m-%d",
                ).date()

                # AAA's Saturday slot is treated as weekly television,
                # even when an episode carries a special event name.
                # Standalone AAA events on every other day are included.
                if parsed_date.weekday() == 5:
                    continue

                parsed_rows.append({
                    "name": event_name,
                    "date": event_date,
                    "venue": venue or "TBA",
                    "city": city or "TBA",
                    "network": "YouTube",
                    "promotion": "AAA",
                })

    event_counts = {}

    for event in parsed_rows:
        name = event["name"]
        event_counts[name] = event_counts.get(name, 0) + 1

    event_numbers = {}
    parsed_events = []

    for event in parsed_rows:
        name = event["name"]

        if event_counts[name] > 1:
            event_numbers[name] = event_numbers.get(name, 0) + 1
            event["name"] = f"{name} Night {event_numbers[name]}"

        parsed_events.append(event)

    validate_source(
        "AAA",
        heading is not None and year_table_count > 0,
        parsed_events,
        previous_events,
        {"AAA"},
    )
    return parsed_events


def scrape_aew(previous_events):
    url = (
        "https://en.wikipedia.org/wiki/"
        "List_of_All_Elite_Wrestling_pay-per-view_events"
    )
    soup = fetch_soup(url)
    heading = find_heading(soup, "Upcoming events")
    tables = find_tables_in_section(
        heading,
        required_words=("event", "date", "location", "venue"),
    )
    parsed_events = []

    for year, table in tables:
        indexes, rows = require_columns(
            "AEW",
            table,
            {
                "event": ("event",),
                "date": ("date",),
                "city": ("location", "city"),
                "venue": ("venue",),
            },
        )

        for row in rows:
            event_name = row_value(row, indexes["event"])
            event_date = parse_complete_date(
                row_value(row, indexes["date"]),
                year=year,
            )

            if not event_name or event_date is None:
                continue

            parsed_events.append({
                "name": event_name,
                "date": event_date,
                "city": row_value(row, indexes["city"]),
                "venue": row_value(row, indexes["venue"]),
                "network": "PPV",
                "promotion": "AEW",
            })

    validate_source(
        "AEW",
        bool(tables),
        parsed_events,
        previous_events,
        {"AEW"},
    )
    return parsed_events


def scrape_roh(previous_events):
    url = (
        "https://en.wikipedia.org/wiki/"
        "List_of_Ring_of_Honor_pay-per-view_and_livestreaming_events"
    )
    soup = fetch_soup(url)
    heading = find_heading(soup, "Upcoming")
    tables = find_tables_in_section(
        heading,
        required_words=("date", "event", "venue", "location"),
    )
    parsed_events = []

    for year, table in tables:
        indexes, rows = require_columns(
            "ROH",
            table,
            {
                "date": ("date",),
                "event": ("event",),
                "venue": ("venue",),
                "city": ("location", "city"),
            },
        )

        for row in rows:
            event_name = row_value(row, indexes["event"])
            event_date = parse_complete_date(
                row_value(row, indexes["date"]),
                year=year,
            )

            if not event_name or event_date is None:
                continue

            parsed_events.append({
                "date": event_date,
                "name": event_name,
                "venue": row_value(row, indexes["venue"]),
                "city": row_value(row, indexes["city"]),
                "network": "PPV",
                "promotion": "ROH",
            })

    validate_source(
        "ROH",
        bool(tables),
        parsed_events,
        previous_events,
        {"ROH"},
    )
    return parsed_events


def filter_events_by_retention(events):
    retention_start = calendar_today() - timedelta(
        days=PAST_EVENT_RETENTION_DAYS
    )
    kept_events = []
    removed_count = 0

    for event in events:
        event_date = parse_stored_date(event)

        if event_date is None:
            raise RuntimeError(
                f"Invalid event date for {event.get('name', 'unknown event')}: "
                f"{event.get('date', '')}"
            )

        if event_date < retention_start:
            removed_count += 1
            continue

        kept_events.append(event)

    return kept_events, removed_count


def retain_recent_past_events(events, previous_events):
    today = calendar_today()
    retention_start = today - timedelta(
        days=PAST_EVENT_RETENTION_DAYS
    )
    current_keys = {event_key(event) for event in events}

    # If a currently scraped WWE event has been moved from its physical date
    # to an explicit air date, do not also retain the previous physical-date
    # copy as recent history. It is the same event, not a second event.
    superseded_source_keys = {
        (
            event.get("promotion", ""),
            normalize_text(event.get("name", "")),
            event.get("_source_date", ""),
        )
        for event in events
        if event.get("_source_date")
        and event.get("_source_date") != event.get("date")
    }

    retained_count = 0

    for previous_event in previous_events:
        key = event_key(previous_event)

        if key in current_keys:
            continue

        previous_source_key = (
            previous_event.get("promotion", ""),
            normalize_text(previous_event.get("name", "")),
            previous_event.get("date", ""),
        )

        if previous_source_key in superseded_source_keys:
            continue

        previous_date = parse_stored_date(previous_event)

        if (
            previous_date is not None
            and retention_start <= previous_date <= today
        ):
            events.append(dict(previous_event))
            current_keys.add(key)
            retained_count += 1

    return retained_count


def subtitle_variant_names(first_name, second_name):
    """Recognize the same event with an added colon subtitle."""
    first = normalize_text(first_name)
    second = normalize_text(second_name)
    return (
        first.startswith(second + ":")
        or second.startswith(first + ":")
    )


def matching_wwe_aaa_source_events(wwe_event, aaa_event):
    """Match physical events across WWE and AAA, including titled variants."""
    if (
        wwe_event.get("promotion") not in {"WWE", "WWE/AAA"}
        or aaa_event.get("promotion") != "AAA"
    ):
        return False

    wwe_date = wwe_event.get("_source_date") or wwe_event.get("date")
    if wwe_date != aaa_event.get("date"):
        return False

    if normalize_text(wwe_event.get("name", "")) == normalize_text(
        aaa_event.get("name", "")
    ):
        return True

    return (
        subtitle_variant_names(
            wwe_event.get("name", ""),
            aaa_event.get("name", ""),
        )
        and bool(normalize_text(wwe_event.get("venue", "")))
        and normalize_text(wwe_event.get("venue", ""))
        == normalize_text(aaa_event.get("venue", ""))
    )


def apply_doomsday_premiere(events):
    """Use the announced December 16 ESPN premiere, not the taping date."""
    aliases = {"worlds collide", "worlds collide: doomsday"}
    dates = {"2026-12-15", "2026-12-16"}
    events = [
        event for event in events
        if not (
            event.get("promotion") in {"WWE", "WWE/AAA", "AAA", "NXT"}
            and normalize_text(event.get("name", "")) in aliases
            and (event.get("_source_date") in dates or event.get("date") in dates)
        )
    ]
    # The announced broadcast is authoritative even if Wikipedia lags.
    if calendar_today() <= date(2026, 12, 16) + timedelta(days=PAST_EVENT_RETENTION_DAYS):
        events.append({
            "name": "Worlds Collide: Doomsday",
            "promotion": "WWE/AAA",
            "date": "2026-12-16",
            "_source_date": "2026-12-15",
            "venue": "ESPN Wide World of Sports Complex",
            "city": "Orlando, Florida",
            "network": "ESPN app / Disney+",
        })
    return events


def suppress_aaa_duplicates(events):
    """Emit one WWE/AAA event when WWE and AAA list the same physical show."""
    wwe_events = [
        event for event in events
        if event.get("promotion") in {"WWE", "WWE/AAA"}
    ]
    filtered_events = []
    suppressed_count = 0

    for event in events:
        if event.get("promotion") != "AAA":
            filtered_events.append(event)
            continue

        matches = [
            wwe for wwe in wwe_events
            if matching_wwe_aaa_source_events(wwe, event)
        ]
        if len(matches) == 1:
            wwe = matches[0]
            # Both source schedules independently list the same event.
            # Retain WWE's existing name and UID, even if Wikipedia has
            # temporarily lost its co-produced row color.
            if wwe.get("promotion") == "WWE":
                wwe["promotion"] = "WWE/AAA"
                wwe["network"] = "YouTube"
            suppressed_count += 1
            continue

        filtered_events.append(event)

    return filtered_events, suppressed_count


def deduplicate_events(events):
    unique_events = []
    seen_keys = set()

    for event in events:
        key = event_key(event)

        if key in seen_keys:
            continue

        seen_keys.add(key)
        unique_events.append(event)

    return unique_events



def matching_snme_rename(first, second):
    """Match WWE SNME title changes only with corroborating date and venue."""
    if first.get("promotion") != "WWE" or second.get("promotion") != "WWE":
        return False
    if not first.get("date") or first.get("date") != second.get("date"):
        return False
    venue = normalize_text(first.get("venue", ""))
    if venue in {"", "tba", "tbd", "to be announced"} or venue != normalize_text(second.get("venue", "")):
        return False
    def series_title(event):
        name = normalize_text(event.get("name", "")).replace("’", "'")
        return bool(re.fullmatch(r" saturday night's main event(?:\s*:\s*.+|\s+[ivxlcdm]+|\s+\d+)?".strip(), name))
    return series_title(first) and series_title(second)


def guard_upcoming_event_losses(events, previous_events):
    """Fail closed if a previously published future event vanishes.

    A changed date or promotion does not count as a disappearance when the
    normalized event name still matches within the rescheduling window.
    This intentionally requires review for a genuine cancellation or rename;
    it avoids silently removing subscriber events due to Wikipedia edits.
    Events taking place today or earlier follow the existing retention rule.
    """
    today = calendar_today()
    current = [
        event for event in events
        if (parse_stored_date(event) or date.min) >= today
    ]
    missing = []

    for previous in previous_events:
        previous_date = parse_stored_date(previous)
        if previous_date is None or previous_date <= today:
            continue
        previous_name = normalize_text(previous.get("name", ""))
        matched = any(
            (
                normalize_text(event.get("name", "")) == previous_name
                or matching_snme_rename(previous, event)
                or (
                    previous.get("promotion") == "AAA"
                    and event.get("promotion") == "WWE/AAA"
                    and event.get("date") == previous.get("date")
                    and bool(normalize_text(previous.get("venue", "")))
                    and normalize_text(event.get("venue", ""))
                    == normalize_text(previous.get("venue", ""))
                    and subtitle_variant_names(
                        previous.get("name", ""),
                        event.get("name", ""),
                    )
                )
            )
            and abs((parse_stored_date(event) - previous_date).days)
            <= MAX_RESCHEDULE_MATCH_DAYS
            for event in current
        )

        if not matched:
            missing.append(previous)

    if missing:
        details = "; ".join(
            f"{event.get('promotion', '?')} {event.get('name', '?')}"
            f" ({event.get('date', '?')})"
            for event in missing
        )
        raise RuntimeError(
            "Unexpected loss of previously published future event(s): "
            + details
            + ". Calendar publication stopped. Check Wikipedia/source "
              "changes and confirm cancellations or renames before "
              "removing anything from data/events.json."
        )


def write_events_atomically(events):
    """Write only when semantic content changes; preserve stable git output."""
    content = json.dumps(events, indent=2, ensure_ascii=False) + "\n"
    EVENTS_FILE.parent.mkdir(parents=True, exist_ok=True)

    if EVENTS_FILE.exists() and EVENTS_FILE.read_text(
        encoding="utf-8"
    ) == content:
        return

    temporary_file = EVENTS_FILE.with_suffix(".json.tmp")
    temporary_file.write_text(content, encoding="utf-8")
    temporary_file.replace(EVENTS_FILE)


def main():
    previous_events = load_previous_events()

    events = []
    events.extend(scrape_wwe(previous_events))
    events.extend(scrape_aaa(previous_events))
    events.extend(scrape_aew(previous_events))
    events.extend(scrape_roh(previous_events))

    events = apply_doomsday_premiere(events)

    events, suppressed_aaa_count = suppress_aaa_duplicates(events)
    events = deduplicate_events(events)
    events, removed_stale_count = filter_events_by_retention(events)
    retained_count = retain_recent_past_events(
        events,
        previous_events,
    )
    events = deduplicate_events(events)
    guard_upcoming_event_losses(events, previous_events)
    assign_stable_metadata(events, previous_events)

    # Internal source metadata is needed only while reconciling this scrape.
    # Do not persist it in data/events.json.
    for event in events:
        event.pop("_source_date", None)

    events.sort(
        key=lambda event: (
            event["date"],
            event.get("promotion", ""),
            event.get("name", ""),
        )
    )

    write_events_atomically(events)

    print(
        f"Suppressed {suppressed_aaa_count} AAA duplicates "
        "already supplied by WWE/AAA"
    )
    print(f"Filtered {removed_stale_count} stale scraped events")
    print(f"Retained {retained_count} recent past events")
    print(f"Generated {len(events)} events")


if __name__ == "__main__":
    main()