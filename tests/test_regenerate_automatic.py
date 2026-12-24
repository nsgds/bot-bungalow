"""M20 with the scheduler running: an automatic turn (typed by no one) and a
fork's copied turn are ``not_regenerable``, the chat left as it was."""

from automatic_fixtures import ASKED, RoutedFake, quiet
from test_answering import ask
from test_automatic import App, automatic, fake_openai  # noqa: F401 — fixtures
from test_messaging import detail, garden
from test_tool_loop import ALICE

JSON = {"Content-Type": "application/json"}


async def test_an_automatic_turn_and_a_copied_one_are_not_regenerable(
    automatic: App,  # noqa: F811
    fake_openai: RoutedFake,  # noqa: F811
) -> None:
    app, client = automatic
    planner, researcher = await garden(app, client, "Planner", "Researcher")
    fake_openai.route(ASKED, ["In 1999."])
    fake_openai.route("[Answer from chat", ["Thanks."])
    await ask(client, fake_openai, planner, "#2", "What year was it?")
    await quiet(app)
    source = await detail(client, researcher)
    assert source["messages"][0]["origin"] == "auto"
    named = {"user_id": source["messages"][0]["id"], "reply_id": source["messages"][-1]["id"]}
    response = await client.post(
        f"/api/conversations/{researcher}/regenerate", json=named, headers=ALICE | JSON
    )
    assert response.status_code == 422, response.text
    assert response.json() == {"detail": {"error": "not_regenerable"}}
    assert await detail(client, researcher) == source

    response = await client.post(
        f"/api/conversations/{researcher}/fork",
        json={
            "at_message_id": source["messages"][-1]["id"],
            "endpoint_id": "ep-1",
            "model": "test-model",
        },
        headers=ALICE,
    )
    assert response.status_code == 201, response.text
    made = response.json()["id"]
    copy = await detail(client, made)
    named = {"user_id": copy["messages"][0]["id"], "reply_id": copy["messages"][-1]["id"]}
    response = await client.post(
        f"/api/conversations/{made}/regenerate", json=named, headers=ALICE | JSON
    )
    assert response.json() == {"detail": {"error": "not_regenerable"}}
    assert await detail(client, made) == copy
    await quiet(app)
