"""Celery application configuration and periodic Beat schedule."""

from celery import Celery
from celery.schedules import crontab

from nyaya.config import get_settings


def make_celery() -> Celery:
    settings = get_settings()
    broker_url = settings.redis_url.get_secret_value()

    app = Celery("nyaya", broker=broker_url, backend=broker_url, include=["nyaya.ingest.tasks"])
    app.conf.update(
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        timezone="UTC",
        enable_utc=True,
        # Reliability: ack after completion so a killed worker's task is redelivered
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        broker_transport_options={"visibility_timeout": 3600},
        # Beat periodic tasks
        beat_schedule={
            "cleanup-expired-refresh-tokens": {
                "task": "nyaya.ingest.tasks.cleanup_expired_refresh_tokens",
                "schedule": crontab(minute=0, hour="*/6"),
            },
        },
    )
    return app


celery_app = make_celery()