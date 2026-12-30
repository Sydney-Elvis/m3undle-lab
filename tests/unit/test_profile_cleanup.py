import pytest

from m3undle_lab.api import M3UndleClient


class FakeClient(M3UndleClient):
    """Answers like the product: a provider created without a profile gets its own."""

    def __init__(self):
        super().__init__("http://lab.invalid")
        self.profiles = {"delta-id"}
        self.providers = {"delta-provider"}
        self.busy = 0

    def wait_snapshot_idle(self, **_):
        return True

    def _request(self, method, path, *, body=None, **_):
        kind, _, item = path.removeprefix("/api/v1/").partition("/")
        if method == "GET":
            return 200, [{"providerId": p} for p in sorted(self.providers)]
        if method == "DELETE":
            if self.busy:
                self.busy -= 1
                return 409, "refreshing"
            getattr(self, kind).discard(item)
            return 204, None
        name = body["name"]
        action = "updated" if name == "delta" else "created"
        profile = f"{name}-id"
        self.profiles.add(profile)
        self.providers.add(f"{name}-provider")
        provider = {"providerId": f"{name}-provider", "associatedProfileIds": [profile]}
        return 200, {"action": action, "provider": provider} if item == "upsert" else provider


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(M3UndleClient, "_created_profile_ids", set())
    monkeypatch.setattr("m3undle_lab.api.time.sleep", lambda _: None)


def test_only_profiles_the_suites_created_are_deleted():
    client = FakeClient()
    client.upsert_provider(name="hls", playlist_url="http://sim")
    client.create_xtream_provider(name="xtr", xtream_base_url="http://sim", xtream_username="u", xtream_password="p")
    client.upsert_provider(name="delta", playlist_url="http://sim")
    client.busy = 1
    client.clear_existing_providers()
    assert client.profiles == {"delta-id"}
    assert client._created_profile_ids == set()


def test_a_profile_that_cannot_be_deleted_does_not_fail_setup(capsys):
    client = FakeClient()
    client.upsert_provider(name="hls", playlist_url="http://sim")
    client.providers.clear()
    client.busy = 10**9
    client.delete_created_profiles(timeout_seconds=0)
    assert "was not deleted" in capsys.readouterr().out
    assert client._created_profile_ids == {"hls-id"}
