from datetime import UTC, datetime

from sunday_service.providers.listing import parse_listing


def test_new_listing_uses_explicit_teams_eastern_time_and_same_site() -> None:
    card = (
        '<a href="{url}"><img alt="NFL"><h3>North Harbor Owls vs South Valley Foxes</h3>'
        "<p>{time} ET - {date}</p></a>"
    )
    html = card.format(url="/live/nfl/owls-foxes-1", time="13:00", date="Feb/16/2025")
    html += html
    html += card.format(url="https://ads.example/live/nfl/fake", time="13:00", date="Feb/16/2025")
    html += card.format(url="/live/nfl/bad-date", time="13:00", date="Dec/99/2026")
    html += card.format(url="/live-event/nfl-redzone", time="13:00", date="Feb/16/2025")
    games = parse_listing(html, "https://sports.example/nflstreams")
    assert len(games) == 1
    assert games[0].teams == ("North Harbor Owls", "South Valley Foxes")
    assert games[0].start == datetime(2025, 2, 16, 18, tzinfo=UTC)
    summer = parse_listing(
        card.format(url="/live/nfl/summer", time="13:00", date="Sep/13/2026"),
        "https://sports.example/nflstreams",
    )
    assert summer[0].start == datetime(2026, 9, 13, 17, tzinfo=UTC)
