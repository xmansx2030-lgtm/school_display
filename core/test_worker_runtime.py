"""Long-running workers must survive a dropped database connection.

They loop outside the request cycle, so Django never replaces a broken
connection for them. A full disk once cut PostgreSQL off: some workers kept
polling a dead connection for good and still reported themselves healthy.
"""
from io import StringIO
from unittest import skipUnless
from unittest.mock import Mock, patch

import psycopg
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.db import OperationalError, connection
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings

from core.worker_runtime import refresh_database_connections

COMMANDS = {
    "screen_monitor_worker": "core.management.commands.screen_monitor_worker",
    "telegram_alert_worker": "telegram_alerts.management.commands.telegram_alert_worker",
    "email_notification_worker": "subscriptions.management.commands.email_notification_worker",
    "moyasar_reconciliation_worker": "subscriptions.management.commands.moyasar_reconciliation_worker",
    "tamara_reconciliation_worker": "subscriptions.management.commands.tamara_reconciliation_worker",
    "display_wake_scheduler": "schedule.management.commands.display_wake_scheduler",
}
HEALTH_CHECKS = {
    "screen_monitor_worker": ("screen_monitor_worker", "--healthcheck"),
    "telegram_alert_worker": ("telegram_alert_health",),
    "email_notification_worker": ("email_notification_worker", "--healthcheck"),
    "moyasar_reconciliation_worker": ("moyasar_reconciliation_worker", "--healthcheck"),
    "tamara_reconciliation_worker": ("tamara_reconciliation_worker", "--healthcheck"),
    "display_wake_scheduler": ("display_runtime_health", "wake-scheduler"),
}
# The first database call of each cycle.
FIRST_STEP = {
    "screen_monitor_worker": "scan_screens",
    "telegram_alert_worker": "enqueue_expiry_reminders",
    "email_notification_worker": "reconcile_missing_invoices",
    "moyasar_reconciliation_worker": "reconcile_pending_checkouts",
    "tamara_reconciliation_worker": "reconcile_pending_checkouts",
    "display_wake_scheduler": "SchoolSettings",
}
workers_enabled = override_settings(
    TELEGRAM_ALERTS_ENABLED=True,
    TELEGRAM_BOT_TOKEN="test",
    TELEGRAM_ADMIN_CHAT_ID="test",
    MOYASAR_ENABLED=True,
    TAMARA_ENABLED=True,
    TRANSACTIONAL_EMAIL_ENABLED=False,
    MAIL_DELIVERY_RECONCILE_ENABLED=False,
)


class StopWorker(BaseException):
    """Ends an endless loop; not an Exception, so no worker can swallow it."""


def is_healthy(name):
    try:
        call_command(*HEALTH_CHECKS[name], stdout=StringIO())
    except (CommandError, SystemExit):
        return False
    return True


def run_cycles(name, *between):
    """Run the real loop, calling one hook in place of each sleep, then stop."""
    hooks = iter(between)

    def sleep(_seconds):
        hook = next(hooks, None)
        if hook is None:
            raise StopWorker
        hook()

    with patch(f"{COMMANDS[name]}.time.sleep", side_effect=sleep):
        try:
            call_command(name, stdout=StringIO())
        except StopWorker:
            pass


class RefreshDatabaseConnectionsTests(SimpleTestCase):
    databases = {"default"}

    def _refresh(self, *, in_atomic_block):
        conn = Mock(in_atomic_block=in_atomic_block)
        with patch("core.worker_runtime.connections") as connections:
            connections.all.return_value = [conn]
            refresh_database_connections()
        return conn.close_if_unusable_or_obsolete.call_count

    def test_checks_idle_connections_and_leaves_open_transactions_alone(self):
        self.assertEqual(self._refresh(in_atomic_block=False), 1)
        self.assertEqual(self._refresh(in_atomic_block=True), 0)

    def test_reused_connections_are_health_checked(self):
        self.assertTrue(connection.settings_dict["CONN_HEALTH_CHECKS"])


@workers_enabled
class WorkerHealthTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def test_failed_cycle_is_unhealthy_and_the_next_good_one_recovers(self):
        for name, module in COMMANDS.items():
            with self.subTest(worker=name):
                cache.clear()
                seen = []
                failing = patch(f"{module}.{FIRST_STEP[name]}")
                step = failing.start()
                target = step.objects.filter if name == "display_wake_scheduler" else step
                target.side_effect = OperationalError("the connection is closed")

                def after_failure():
                    seen.append(is_healthy(name))
                    failing.stop()

                with self.assertLogs(level="ERROR"):
                    run_cycles(name, after_failure, lambda: seen.append(is_healthy(name)))
                self.assertEqual(seen, [False, True])

    def test_repeated_failure_stays_visible_during_the_next_attempt(self):
        for name in ("email_notification_worker", "moyasar_reconciliation_worker", "tamara_reconciliation_worker"):
            with self.subTest(worker=name):
                cache.clear()
                seen = []

                def fail(*_args, **_kwargs):
                    seen.append(is_healthy(name))
                    raise OperationalError("the connection is closed")

                with patch(f"{COMMANDS[name]}.{FIRST_STEP[name]}", side_effect=fail), self.assertLogs(level="ERROR"):
                    run_cycles(name, lambda: None)
                # A fresh start is not a failure; a second attempt after one is.
                self.assertEqual(seen, [True, False])

    def test_heartbeat_write_failure_does_not_end_the_worker(self):
        for name, target in (
            ("email_notification_worker", "subscriptions.email_notifications.cache"),
            ("moyasar_reconciliation_worker", "subscriptions.moyasar_processing.cache"),
            ("tamara_reconciliation_worker", "subscriptions.tamara_processing.cache"),
            ("screen_monitor_worker", "core.management.commands.screen_monitor_worker.cache"),
        ):
            with self.subTest(worker=name):
                cycles = []
                with patch(target) as broken, self.assertLogs(level="ERROR"):
                    broken.set.side_effect = ConnectionError("redis is down")
                    run_cycles(name, lambda: cycles.append(1), lambda: cycles.append(2))
                self.assertEqual(cycles, [1, 2])

    def test_single_run_still_reports_a_monitoring_failure(self):
        with patch(f"{COMMANDS['screen_monitor_worker']}.scan_screens", side_effect=OperationalError("down")):
            with self.assertRaises(OperationalError):
                call_command("screen_monitor_worker", "--once", stdout=StringIO())

    def test_email_worker_health_is_checked_while_email_is_disabled(self):
        self.assertFalse(is_healthy("email_notification_worker"))


@skipUnless(connection.vendor == "postgresql", "Needs a real PostgreSQL connection to drop")
@workers_enabled
class DroppedConnectionTests(TransactionTestCase):
    """Cut the worker's own connection from the server side, mid-loop."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def drop_connection(self):
        db = connection.settings_dict
        pid = connection.connection.info.backend_pid
        with psycopg.connect(
            host=db["HOST"], port=db["PORT"] or 5432, user=db["USER"], password=db["PASSWORD"],
            dbname=db["NAME"], autocommit=True,
        ) as admin:
            admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
        return pid

    def test_every_polling_worker_reconnects_on_the_next_cycle(self):
        for name in COMMANDS:
            with self.subTest(worker=name):
                cache.clear()
                seen, dropped = [], []

                def drop():
                    seen.append(is_healthy(name))
                    dropped.append(self.drop_connection())
                    cache.clear()

                with self.assertNoLogs(level="ERROR"):
                    run_cycles(name, drop, lambda: seen.append(is_healthy(name)))
                self.assertEqual(seen, [True, True])
                self.assertNotEqual(connection.connection.info.backend_pid, dropped[0])

    def test_snapshot_worker_does_not_lose_the_next_job(self):
        from core.models import School

        module = "schedule.management.commands.display_snapshot_worker"
        handed_out, built = [], []

        def jobs(**_kwargs):
            if len(handed_out) == 2:
                raise StopWorker
            if handed_out:
                self.drop_connection()
            handed_out.append(True)
            return {"school_id": 1, "rev": len(handed_out), "day_key": "d", "job_id": str(len(handed_out))}

        def build(**_kwargs):
            School.objects.count()
            built.append(True)
            return {"ok": True}

        with (
            patch(f"{module}.dequeue_snapshot_build", side_effect=jobs),
            patch(f"{module}.acquire_snapshot_job_lock", return_value=(True, "", "")),
            patch(f"{module}.materialize_snapshot_for_school", side_effect=build),
            patch(f"{module}.complete_snapshot_job"),
            self.assertNoLogs(level="ERROR"),
            self.assertRaises(StopWorker),
        ):
            call_command("display_snapshot_worker", stdout=StringIO())
        self.assertEqual(len(built), 2)
