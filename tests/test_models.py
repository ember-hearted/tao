import base64
import json
from io import BytesIO

import pytest
from PIL import Image

from tao.ai.images import offload_images, prepare_images
from tao.ai.models import ModelCatalog
from tao.ai.provider import Chat
from tao.ai.types import Message, Request


@pytest.fixture
def catalog(tmp_path):
    return ModelCatalog(tmp_path / "user" / "models.json")


def test_overrides(catalog):
    base = catalog.get("gpt-4o-mini")
    user = {**base, "window": 20480}
    assert catalog.save(user) == user
    assert ModelCatalog(catalog.path).get(base["id"]) == user
    catalog.delete(base["id"])
    assert json.loads(catalog.path.read_text()) == dict(models=[], deleted=[base["id"]])
    with pytest.raises(KeyError):
        ModelCatalog(catalog.path).get(base["id"])
    catalog.save(base)
    assert catalog.get(base["id"]) == base
    catalog.save({**base, "id": "local"})
    catalog.delete("local")
    assert not json.loads(catalog.path.read_text())["deleted"]


@pytest.mark.parametrize(
    "invalid",
    [
        {"input": ["voice"]},
        {"input": []},
        {"input": ["text", "text"]},
        {"input_limits": {"max_edge": 0}},
        {"input_limits": {"max_images": 1.5}},
        {"input_limits": {"max_bytes": 0}},
        {"window": False},
        {"model": ""},
        {"provider": "fake"},
        {"base_url": "file:///home"},
        {"base_url": "https://admin:passwd@test.example"},
        {"base_url": "https://test.example/v1?k=token"},
        {"key": "secret"},
    ],
)
def test_invalid(catalog, invalid):
    with pytest.raises(ValueError):
        catalog.save({**catalog.list()[0], **invalid})
    assert not catalog.path.exists()


def test_corrupt_override_is_not_lost(catalog):
    model = catalog.list()[0]
    catalog.path.parent.mkdir()
    catalog.path.write_text("{")
    with pytest.raises(ValueError):
        catalog.save(model)
    assert catalog.path.read_text() == "{"


def image(format="png"):
    out = BytesIO()
    Image.new("RGB", (80, 40), "red").save(out, format=format)
    return f"data:image/{format};base64," + base64.b64encode(out.getvalue()).decode()


@pytest.mark.parametrize("fmt", ["png", "jpeg", "webp"])
def test_scaling(catalog, fmt):
    config = catalog.list()[0]
    source = image(fmt)
    assert prepare_images([source], config) == (source,)
    config["input_limits"]["max_edge"] = 32
    (scaled,) = prepare_images([source], config)
    with Image.open(BytesIO(base64.b64decode(scaled.partition(",")[2]))) as img:
        assert img.size == (32, 16)


def test_image_errors(catalog):
    config = catalog.list()[0]
    for values in [
        [image()] * 5,
        ["https://remote/pic.png"],
        ["data:image/png;base64,AA=="],
        [image().replace("png", "jpeg")],
    ]:
        with pytest.raises(ValueError):
            prepare_images(values, config)
    with pytest.raises(ValueError):
        prepare_images([image()], {"input": ["text"]})


def test_image_payloads():
    uri = image()
    r = Request(messages=(Message(role="user", content="describe", images=(uri,)),))
    for anthropic in (True, False):
        body = Chat("https://example.org/v1", "test", anthropic=anthropic).payload(r)
        text, picture = body["messages"][0]["content"]
        assert text == {"type": "text", "text": "describe"}
        if anthropic:
            assert picture["source"]["media_type"] == "image/png"
            assert picture["source"]["data"] == uri.partition(",")[2]
        else:
            assert picture["image_url"]["url"] == uri
    assert offload_images(r) == r
    old = offload_images(r, 0).messages[0]
    assert (
        old.images == () and "omitted" in old.content and r.messages[0].images == (uri,)
    )
