import argparse
import json
import re
import time

import pandas as pd
import requests
from bs4 import BeautifulSoup, Tag
from loguru import logger

from nfl_confidence.utils import load_asset

PICKEM_BASE_URL = "https://football.fantasysports.yahoo.com"
DEFAULT_STATE_PATH = "secrets/yahoo_state.json"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)

# Our league's Pick'em group and Luke's team in it. Yahoo gives a group a new ID when it's
# renewed for a new season.
DEFAULT_GROUP_ID = 39345
DEFAULT_TEAM_ID = 3

# Yahoo team abbreviations (e.g. "Sea") -> standardized team names (e.g. "seattle-seahawks")
YAHOO_TEAM_NAMES: dict[str, str] = load_asset("yahoo_team_abbreviations.json")

# Yahoo serves this page title (with a 200 status) when the request isn't logged in
LOGGED_OUT_TITLE = "There was a Problem"

# Group picks table layout: 3 game header rows (favored, spread, underdog), a column header
# row, then one row per member. Columns are a label, one per game, then the weekly total.
GROUP_PICKS_TABLE_CLASS = "yspNflPickGroupPickTable"
N_GAME_HEADER_ROWS = 4
WINNER_CLASS = "yspNflPickWin"
PICK_CELL_PATTERN = re.compile(r"^(?P<team>\S+)\s*\((?P<confidence>\d+)\)$")

# Columns and types of the picks table from parse_group_picks and get_league_picks. correct
# and points are nullable, so mean, sum and count skip pending games.
PICK_DTYPES = {
    "week": "int64",
    "team_id": "int64",
    "team_name": "object",
    "game": "int64",
    "n_games": "int64",
    "favorite": "object",
    "underdog": "object",
    "spread": "float64",
    "winner": "object",
    "pick": "object",
    "confidence": "int64",
    "correct": "boolean",
    "points": "Int64",
}


class YahooLoginError(Exception):
    """The saved Yahoo session is missing or has expired"""


def add_yahoo_args(parser: argparse.ArgumentParser) -> None:
    """Add the --group_id and --state_path arguments every Yahoo script takes

    Args:
        parser (argparse.ArgumentParser): The script's argument parser
    """
    parser.add_argument(
        "--group_id", type=int, default=DEFAULT_GROUP_ID, help="Yahoo Pick'em group ID"
    )
    parser.add_argument(
        "--state_path",
        type=str,
        default=DEFAULT_STATE_PATH,
        help="Yahoo session saved by scripts/yahoo_login.py",
    )


def group_picks_url(group_id: int, week: int | None = None) -> str:
    """Build the URL of a Pick'em group's group picks page

    Args:
        group_id (int): Pick'em group ID
        week (int | None, optional): Week to show. Defaults to None, which shows Yahoo's
            current week.

    Returns:
        str: Full URL
    """
    url = f"{PICKEM_BASE_URL}/pickem/{group_id}/grouppicks"
    return url if week is None else f"{url}?week={week}"


def get_session(state_path: str = DEFAULT_STATE_PATH) -> requests.Session:
    """Build a requests session carrying the Yahoo cookies saved by scripts/yahoo_login.py

    Args:
        state_path (str, optional): Path to the Playwright storage state JSON.
            Defaults to DEFAULT_STATE_PATH.

    Returns:
        requests.Session: Session with Yahoo login cookies set
    """
    with open(state_path) as f:
        state = json.load(f)
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    for cookie in state["cookies"]:
        session.cookies.set(
            cookie["name"], cookie["value"], domain=cookie["domain"], path=cookie["path"]
        )
    return session


def get_page(session: requests.Session, url: str) -> str:
    """GET a pickem page, raising if the session is no longer logged in

    Args:
        session (requests.Session): Session from get_session
        url (str): Page URL

    Raises:
        YahooLoginError: If Yahoo redirects to its login pages or serves its logged-out page

    Returns:
        str: Page HTML
    """
    response = session.get(url)
    response.raise_for_status()
    title = re.search(r"<title>(.*?)</title>", response.text, re.S)
    redirected = not response.url.startswith(PICKEM_BASE_URL)
    if redirected or (title is not None and LOGGED_OUT_TITLE in title.group(1)):
        raise YahooLoginError(
            f"Not logged in to Yahoo when fetching {url}. Re-run scripts/yahoo_login.py"
        )
    return response.text


def _classes(cell: Tag) -> list[str]:
    return cell.get("class") or []


def get_current_week(html: str) -> int:
    """Get the week Yahoo selects by default on a group picks page

    Args:
        html (str): HTML of /pickem/{group_id}/grouppicks, without a week param

    Raises:
        ValueError: If the selected week can't be found

    Returns:
        int: Current week number
    """
    soup = BeautifulSoup(html, "html.parser")
    selected = soup.select_one('li.selected a[href*="grouppicks?week="]')
    if selected is None:
        raise ValueError("Couldn't find the selected week on the group picks page")
    return int(re.search(r"week=(\d+)", selected["href"]).group(1))


def _get_table_rows(html: str, week: int) -> list[Tag]:
    table = BeautifulSoup(html, "html.parser").find("table", class_=GROUP_PICKS_TABLE_CLASS)
    if table is None:
        raise ValueError(f"No group picks table found for week {week}")
    return table.find_all("tr")


def _parse_games(rows: list[Tag]) -> list[dict]:
    favored, spreads, underdogs = [row.find_all("td")[1:-1] for row in rows[:3]]
    games = []
    for favorite_cell, spread_cell, underdog_cell in zip(favored, spreads, underdogs, strict=True):
        winner = None
        if WINNER_CLASS in _classes(favorite_cell):
            winner = favorite_cell.get_text(strip=True)
        elif WINNER_CLASS in _classes(underdog_cell):
            winner = underdog_cell.get_text(strip=True)
        spread = spread_cell.get_text(strip=True)
        games.append(
            {
                "favorite": favorite_cell.get_text(strip=True),
                "underdog": underdog_cell.get_text(strip=True),
                # Yahoo shows "--" for games without a line yet
                "spread": float(spread) if re.fullmatch(r"[\d.]+", spread) else None,
                "winner": winner,
            }
        )
    return games


def parse_week_games(html: str, week: int) -> pd.DataFrame:
    """Parse the games on a group picks page, including games whose picks are still hidden

    Args:
        html (str): HTML of /pickem/{group_id}/grouppicks?week={week}
        week (int): Week number the page is for

    Returns:
        pd.DataFrame: Columns game, favorite, underdog, spread, winner (None until final)
    """
    games = pd.DataFrame(_parse_games(_get_table_rows(html, week)))
    games.insert(0, "game", range(1, len(games) + 1))
    return games


def _picks_table(records: list[dict]) -> pd.DataFrame:
    # Fixed columns and types, so an empty table matches a real one
    return pd.DataFrame(records, columns=list(PICK_DTYPES)).astype(PICK_DTYPES)


def parse_group_picks(html: str, week: int) -> pd.DataFrame:
    """Parse a group picks page into one row per (member, game). Skips picks Yahoo hides
    (other members' picks on games that haven't kicked off; your own row shows yours) and picks
    not made yet. Pending games have correct and points missing.

    Args:
        html (str): HTML of /pickem/{group_id}/grouppicks?week={week}
        week (int): Week number the page is for

    Raises:
        ValueError: If the picks table is missing, or a member's points don't add up to
            the weekly total Yahoo shows

    Returns:
        pd.DataFrame: Columns and types from PICK_DTYPES. Yahoo's confidence values for a
            week run from 1 to n_games, the number of games that week.
    """
    rows = _get_table_rows(html, week)
    games = _parse_games(rows)

    # One row per member, with a pick per game and the weekly total at the end
    records = []
    for row in rows[N_GAME_HEADER_ROWS:]:
        cells = row.find_all("td")
        member_link = cells[0].find("a")
        team_id = int(member_link["href"].rstrip("/").split("/")[-1])
        team_name = member_link.get_text(strip=True)
        yahoo_total = int(cells[-1].get_text(strip=True) or 0)

        member_points = 0
        for game_index, (cell, game) in enumerate(zip(cells[1:-1], games, strict=True), start=1):
            text = cell.get_text(" ", strip=True)
            if text in ("", "--"):
                continue  # Pick hidden until the game kicks off, or not made yet
            match = PICK_CELL_PATTERN.match(text)
            if match is None:
                raise ValueError(f"Unrecognized pick cell {text!r} in week {week}")
            confidence = int(match.group("confidence"))
            correct = None
            if "correct" in _classes(cell):
                correct = True
            elif "incorrect" in _classes(cell):
                correct = False
            points = None if correct is None else confidence * correct
            member_points += points or 0
            records.append(
                {
                    "week": week,
                    "team_id": team_id,
                    "team_name": team_name,
                    "game": game_index,
                    "n_games": len(games),
                    **game,
                    "pick": match.group("team"),
                    "confidence": confidence,
                    "correct": correct,
                    "points": points,
                }
            )

        if member_points != yahoo_total:
            raise ValueError(
                f"Week {week} points for {team_name!r} sum to {member_points}, "
                f"but Yahoo shows {yahoo_total}"
            )

    return _picks_table(records)


def get_league_picks(
    session: requests.Session, group_id: int, first_week: int = 1, last_week: int = 18
) -> pd.DataFrame:
    """Fetch and parse every week's group picks, stopping at the first week with no
    visible picks

    Args:
        session (requests.Session): Session from get_session
        group_id (int): Pick'em group ID
        first_week (int, optional): First week to fetch. Defaults to 1.
        last_week (int, optional): Last week to fetch. Defaults to 18.

    Returns:
        pd.DataFrame: All weeks' picks, with the columns from parse_group_picks. Empty if no
            picks are visible.
    """
    weeks = []
    for week in range(first_week, last_week + 1):
        if week > first_week:
            time.sleep(1)  # Go easy on Yahoo
        week_df = parse_group_picks(get_page(session, group_picks_url(group_id, week)), week)
        if week_df.empty:
            logger.info(f"No picks visible yet for week {week}, stopping")
            break
        weeks.append(week_df)
    if not weeks:
        return _picks_table([])
    return pd.concat(weeks, ignore_index=True)


def save_league_picks(picks: pd.DataFrame, path: str) -> None:
    """Save picks to a CSV, e.g. to keep the season after Yahoo takes its pages down

    Args:
        picks (pd.DataFrame): Picks from parse_group_picks or get_league_picks
        path (str): CSV path
    """
    picks.to_csv(path, index=False)


def load_league_picks(path: str) -> pd.DataFrame:
    """Load picks saved by save_league_picks

    Args:
        path (str): CSV path

    Returns:
        pd.DataFrame: Picks, with the columns and types from PICK_DTYPES
    """
    return pd.read_csv(path, dtype=PICK_DTYPES)


def get_weekly_points(picks: pd.DataFrame) -> pd.DataFrame:
    """Total each member's points in each finished week. Weeks with games that haven't kicked
    off are left out, since their totals aren't final.

    Args:
        picks (pd.DataFrame): Picks from parse_group_picks or get_league_picks

    Returns:
        pd.DataFrame: Points, indexed by week, with a column per member named by team_name. A
            member with no picks in a finished week gets 0.
    """
    # Yahoo shows your own picks before kickoff, but other members' only once a game kicks
    # off, so a game has kicked off once more than one member's pick on it is visible. Yahoo
    # shows a tie like a game still being played (no winner, picks not graded), so a week
    # counts as finished as soon as its last game kicks off.
    n_games = picks.groupby("week").n_games.first()
    n_members = picks.groupby(["week", "game"]).team_id.nunique()
    n_kicked_off = (n_members > 1).groupby(level="week").sum()
    is_finished = n_kicked_off == n_games
    if not is_finished.all():
        in_progress = is_finished.index[~is_finished].tolist()
        logger.info(f"Leaving out weeks still in progress: {in_progress}")
    finished = picks[picks.week.isin(is_finished.index[is_finished])]
    points = finished.groupby(["week", "team_name"]).points.sum().unstack(fill_value=0)
    return points.astype("int64")


def select_top_picks(picks: pd.DataFrame) -> pd.DataFrame:
    """Select the picks made at each week's top confidence value. The top value is the week's
    number of games, so 16 normally, and less on bye weeks.

    Args:
        picks (pd.DataFrame): Picks from parse_group_picks or get_league_picks

    Returns:
        pd.DataFrame: The top picks, with the same columns
    """
    return picks[picks.confidence == picks.n_games]


def get_top_picks(picks: pd.DataFrame, team_id: int) -> dict[str, list[int]]:
    """Get the teams a member has picked at each week's top confidence value, e.g. to avoid
    repeat 16s

    Args:
        picks (pd.DataFrame): Picks from parse_group_picks or get_league_picks
        team_id (int): Member whose picks to check

    Returns:
        dict[str, list[int]]: Standardized team name -> weeks it was the top pick
    """
    top_picks = select_top_picks(picks)
    matches = top_picks[top_picks.team_id == team_id]
    teams_picked = {}
    for pick, week in zip(matches.pick, matches.week, strict=True):
        teams_picked.setdefault(YAHOO_TEAM_NAMES[pick], []).append(int(week))
    return teams_picked


def get_matchups(week_games: pd.DataFrame) -> list[frozenset[str]]:
    """Get each game's pair of standardized team names, e.g. to match against the odds API

    Args:
        week_games (pd.DataFrame): Games from parse_week_games

    Returns:
        list[frozenset[str]]: Pair of standardized team names for each game, in order
    """
    return [
        frozenset((YAHOO_TEAM_NAMES[favorite], YAHOO_TEAM_NAMES[underdog]))
        for favorite, underdog in zip(week_games.favorite, week_games.underdog, strict=True)
    ]


def get_open_week(
    session: requests.Session, group_id: int, open_matchups: set[frozenset[str]]
) -> tuple[int, str]:
    """Find the week holding the games that are still open, and its group picks page. Yahoo
    keeps showing last week until it rolls over, so if its current week doesn't hold any of
    them, use the next week.

    Args:
        session (requests.Session): Session from get_session
        group_id (int): Pick'em group ID
        open_matchups (set[frozenset[str]]): Standardized team name pairs of the games that
            haven't started yet

    Returns:
        tuple[int, str]: Week number, and the HTML of its group picks page
    """
    html = get_page(session, group_picks_url(group_id))
    week = get_current_week(html)
    if not open_matchups & set(get_matchups(parse_week_games(html, week))):
        week += 1
        html = get_page(session, group_picks_url(group_id, week))
    return week, html


def get_locked_picks(
    week_games: pd.DataFrame,
    picks: pd.DataFrame,
    team_id: int,
    open_matchups: set[frozenset[str]],
) -> pd.DataFrame:
    """Find the week's games that can no longer be picked, along with one member's picks on
    them

    Args:
        week_games (pd.DataFrame): Games from parse_week_games
        picks (pd.DataFrame): Picks from parse_group_picks for the same week
        team_id (int): Member whose picks to return
        open_matchups (set[frozenset[str]]): Standardized team name pairs of the games that
            haven't started yet

    Raises:
        ValueError: If an open matchup isn't one of the week's games, or a game that isn't
            open hasn't started either (e.g. the odds API doesn't list it yet). It also
            raises for a game in progress when no other member's pick on it is visible, since
            nothing on the page shows the game has started.

    Returns:
        pd.DataFrame: Locked games, with columns from parse_week_games plus the member's pick,
            confidence, and correct (NaN where the member has no visible pick)
    """
    matchups = get_matchups(week_games)
    unknown = open_matchups - set(matchups)
    if unknown:
        raise ValueError(f"Games not in this Yahoo week: {[sorted(m) for m in unknown]}")

    # Yahoo shows other members' picks once a game kicks off, and the winner once it's final.
    # The member's own row isn't used, since it may show their picks before games lock.
    other_picks = picks.loc[picks.team_id != team_id, "game"]
    started = week_games.game.isin(other_picks) | week_games.winner.notna()
    is_open = pd.Series(matchups, index=week_games.index).isin(open_matchups)
    missing = week_games[~is_open & ~started]
    if not missing.empty:
        games = ", ".join(f"{game.favorite} vs {game.underdog}" for game in missing.itertuples())
        raise ValueError(
            f"Can't tell whether these games have started: {games}. The odds API doesn't "
            "list them, and Yahoo shows no other member's pick or a result for them yet. If "
            "they haven't kicked off, the odds API hasn't posted them yet, so rerun later. If "
            "they're in progress and nobody else picked them, rerun once they're final"
        )

    locked = week_games[~is_open]
    member_picks = picks.loc[picks.team_id == team_id, ["game", "pick", "confidence", "correct"]]
    return locked.merge(member_picks, on="game", how="left")
