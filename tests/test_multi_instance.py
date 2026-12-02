"""验证同一 webhook 的管理器、配额和线程不会在通知器实例间串用。"""
from contextlib import ExitStack

from wecom_notifier import WeComNotifier


def test_multi_instance_problem():
    webhook_url = "https://test.webhook.url"

    with WeComNotifier() as notifier1, WeComNotifier() as notifier2:
        manager1 = notifier1._get_or_create_manager(webhook_url)
        manager2 = notifier2._get_or_create_manager(webhook_url)

        assert manager1 is not manager2
        assert manager1.worker_thread is not manager2.worker_thread
        assert manager1.rate_limiter is not manager2.rate_limiter


def test_active_threads_count():
    webhook_url = "https://test.webhook.url"

    with ExitStack() as stack:
        notifiers = [stack.enter_context(WeComNotifier()) for _ in range(3)]
        workers = [
            notifier._get_or_create_manager(webhook_url).worker_thread
            for notifier in notifiers
        ]
        assert len(set(workers)) == 3
        assert all(worker.is_alive() for worker in workers)

    assert not any(worker.is_alive() for worker in workers)
