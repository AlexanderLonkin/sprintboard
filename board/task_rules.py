import re
from datetime import date

from django.db.models import Q
from django.utils import timezone

from core.http import APIError, positive_id, query, text
from .models import Task


MAX_DATABASE_ID = 2**63 - 1
TASK_FIELDS = {"title", "description", "priority", "assignee_id", "due_date"}
TASK_FILTERS = {"status", "priority", "assignee_id", "q", "overdue"}
TRANSITIONS = {
    Task.Status.TODO: {Task.Status.IN_PROGRESS},
    Task.Status.IN_PROGRESS: {Task.Status.TODO, Task.Status.REVIEW},
    Task.Status.REVIEW: {Task.Status.IN_PROGRESS, Task.Status.DONE},
    Task.Status.DONE: {Task.Status.TODO},
}


def task_values(data, project):
    values = data.copy()
    if "title" in data:
        values["title"] = text(data["title"], 200)
    if "description" in data:
        values["description"] = text(data["description"], 10000, blank=True)
    if "priority" in data and data["priority"] not in Task.Priority.values:
        raise APIError("invalid_value")
    if "due_date" in data and data["due_date"] is not None:
        raw = data["due_date"]
        if (
            not isinstance(raw, str)
            or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw)
        ):
            raise APIError("invalid_value")
        try:
            values["due_date"] = date.fromisoformat(raw)
        except ValueError:
            raise APIError("invalid_value") from None
    if "assignee_id" in data and data["assignee_id"] is not None:
        user_id = positive_id(data["assignee_id"])
        if (
            user_id > MAX_DATABASE_ID
            or not project.memberships.filter(user_id=user_id).exists()
        ):
            raise APIError("invalid_assignee")
    return values


def overdue_tasks():
    return Q(due_date__lt=timezone.localdate()) & ~Q(status=Task.Status.DONE)


def filtered_tasks(request, tasks):
    query(request, TASK_FILTERS)
    filters = request.GET
    for field, choices in (
        ("status", Task.Status.values),
        ("priority", Task.Priority.values),
    ):
        if field in filters:
            if filters[field] not in choices:
                raise APIError("invalid_query")
            tasks = tasks.filter(**{field: filters[field]})
    if "assignee_id" in filters:
        raw = filters["assignee_id"]
        if not re.fullmatch(r"[0-9]{1,9}", raw) or int(raw) == 0:
            raise APIError("invalid_query")
        tasks = tasks.filter(assignee_id=int(raw))
    if "q" in filters:
        term = filters["q"].strip()
        if not term or len(term) > 200:
            raise APIError("invalid_query")
        tasks = tasks.filter(
            Q(title__icontains=term) | Q(description__icontains=term),
        )
    if "overdue" in filters:
        value = filters["overdue"]
        if value not in ("true", "false"):
            raise APIError("invalid_query")
        overdue = overdue_tasks()
        tasks = tasks.filter(overdue if value == "true" else ~overdue)
    return tasks
