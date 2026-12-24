"""M18 with the scheduler running: a copied automatic turn keeps its origin,
so its empty start row replays exactly as in the source (the request's
blocks and the line saying no one typed it) and shows as automatic."""

from automatic_fixtures import ASKED, RoutedFake, quiet
from test_answering import ask
from test_automatic import App, automatic, fake_openai  # noqa: F401 — fixtures
from test_messaging import detail, garden
from test_tool_loop import ALICE, answer, bodies, send


async def test_a_copied_automatic_turn_replays_byte_identical(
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
    assert copy["messages"][0]["origin"] == "auto"
    assert copy["messages"][0]["copied"] is True
    answer(fake_openai, "n")
    assert (await send(client, researcher, "go on")).status_code == 201
    from_source = bodies(fake_openai)[-1]["messages"]
    answer(fake_openai, "n")
    assert (await send(client, made, "go on")).status_code == 201
    assert bodies(fake_openai)[-1]["messages"] == from_source
    await quiet(app)
