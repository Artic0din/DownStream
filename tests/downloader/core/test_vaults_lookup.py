import threading
import time
from collections.abc import Iterator
from uuid import UUID

from downstream.downloader.core.vault import Vault
from downstream.downloader.core.vaults import Vaults


class FakeVault(Vault):
    def __init__(self, name: str, key: str | None, delay: float = 0.0, local: bool = False):
        super().__init__(name)
        self.key, self.delay, self.local = key, delay, local
        self.calls = 0
        self.threads: set[int] = set()

    def get_key(self, kid: UUID | str, service: str) -> str | None:
        self.calls += 1
        self.threads.add(threading.get_ident())
        time.sleep(self.delay)
        return self.key

    def get_keys(self, service: str) -> Iterator[tuple[str, str]]:
        return iter(())

    def add_key(self, service: str, kid: UUID | str, key: str) -> bool:
        return False

    def add_keys(self, service: str, kid_keys: dict) -> int:
        return 0

    def get_services(self) -> Iterator[str]:
        return iter(())


def make(*vaults: FakeVault) -> Vaults:
    v = Vaults("SVC")
    v.vaults = list(vaults)
    return v


def test_local_hit_skips_remote() -> None:
    local = FakeVault("local", "aa" * 16, local=True)
    remote = FakeVault("remote", "bb" * 16)
    assert make(remote, local).get_key("kid") == ("aa" * 16, local)
    assert remote.calls == 0


def test_miss_everywhere() -> None:
    assert make(FakeVault("a", None), FakeVault("b", "0" * 32)).get_key("kid") == (None, None)


def test_remote_calls_share_the_same_worker_pool(monkeypatch) -> None:
    from downstream.downloader.core import vaults

    pools = []
    executor = vaults.ThreadPoolExecutor

    def create(**kwargs):
        pool = executor(**kwargs)
        pools.append(pool)
        return pool

    monkeypatch.setattr(vaults, "ThreadPoolExecutor", create)
    with make(FakeVault("remote", None)) as stores:
        assert not pools
        stores.get_key("kid")
        stores.add_key("kid", "aa" * 16)
        stores.add_keys({"kid": "aa" * 16})
    assert len(pools) == 1


def test_close_waits_for_a_push(monkeypatch) -> None:
    remote = FakeVault("remote", None)
    stores = make(remote)
    closed = threading.Event()
    monkeypatch.setattr(remote, "close", closed.set)

    def push(*args):
        stores.close()
        return not closed.is_set()

    monkeypatch.setattr(remote, "add_key", push)
    assert stores.add_key("kid", "aa" * 16) == 1
    assert closed.is_set()


def test_slow_vault_does_not_stall_fast_vault(monkeypatch) -> None:
    slow, fast = FakeVault("slow", None), FakeVault("fast", "bb" * 16, delay=0.005)
    release = threading.Event()
    asked, answered = threading.Event(), []

    def get_key(kid, service):
        asked.set()
        release.wait(60)  # held until every lookup is over: one that waits for it only returns at this limit
        answered.append(kid)

    monkeypatch.setattr(slow, "get_key", get_key)
    with make(slow, fast) as stores:
        try:
            for i in range(20):
                assert stores.get_key(f"kid-{i}") == ("bb" * 16, fast)
                assert not answered, f"lookup {i} waited for the slow vault"
            assert asked.wait(60), "the slow vault was never asked"
        finally:
            release.set()
