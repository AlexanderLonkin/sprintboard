from contextlib import nullcontext
from datetime import date
from functools import wraps

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, Q
from django.http import JsonResponse

from core.http import APIError, body, endpoint, no_content, page, query, text
from .models import HistoryEvent, Membership, Project, Task
from .task_rules import (
    MAX_DATABASE_ID,
    TASK_FIELDS,
    TRANSITIONS,
    filtered_tasks,
    overdue_tasks,
    task_values,
)

PROJECT_OUTPUT = (
    "id", "name", "description", "owner_id", "archived", "created_at",
)
TASK_OUTPUT = (
    "id", "project_id", "title", "description", "reporter_id", "assignee_id",
    "priority", "status", "due_date", "created_at", "updated_at",
)
COMMENT_OUTPUT = ("id", "task_id", "author_id", "text", "created_at")
HISTORY_OUTPUT = ("id", "task_id", "actor_id", "kind", "data", "created_at")


def json_value(value):
    return value.isoformat() if isinstance(value, date) else value


def serialize(record, fields):
    return {field: json_value(getattr(record, field)) for field in fields}


def member_data(membership):
    return {
        "id": membership.user_id,
        "username": membership.user.username,
        "role": (
            "owner" if membership.user_id == membership.project.owner_id
            else "member"
        ),
    }


def atomic_write(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        context = (
            nullcontext() if request.method == "GET" else transaction.atomic()
        )
        with context:
            return view(request, *args, **kwargs)
    return wrapped


def visible_projects(user):
    return Project.objects.filter(memberships__user=user)


def find_record(records, record_id):
    if 1 <= record_id <= MAX_DATABASE_ID:
        record = records.filter(pk=record_id).first()
        if record is not None:
            return record
    raise APIError("not_found", 404)


def visible_task(user, task_id):
    tasks = Task.objects.filter(
        project__in=visible_projects(user),
    ).select_related("project")
    return find_record(tasks, task_id)


def require_owner(project, user):
    if project.owner_id != user.pk:
        raise APIError("forbidden", 403)


def require_active(project):
    if project.archived:
        raise APIError("project_archived", 409)


def patch_body(request, allowed):
    data = body(request, allowed)
    if not data:
        raise APIError("invalid_fields")
    return data


def project_values(data):
    values = data.copy()
    if "name" in data:
        values["name"] = text(data["name"], 100)
    if "description" in data:
        values["description"] = text(data["description"], 2000, blank=True)
    if "archived" in data and type(data["archived"]) is not bool:
        raise APIError("invalid_value")
    return values


@endpoint("GET", "POST")
@atomic_write
def projects(request):
    if request.method == "GET":
        query(request)
        return page(
            request,
            visible_projects(request.user),
            lambda item: serialize(item, PROJECT_OUTPUT),
        )
    values = project_values(body(request, {"name", "description"}, {"name"}))
    project = Project.objects.create(owner=request.user, **values)
    project.memberships.create(user=request.user)
    return JsonResponse(serialize(project, PROJECT_OUTPUT), status=201)


@endpoint("GET", "PATCH")
@atomic_write
def project_detail(request, project_id):
    project = find_record(visible_projects(request.user), project_id)
    if request.method == "PATCH":
        require_owner(project, request.user)
        values = project_values(
            patch_body(request, {"name", "description", "archived"}),
        )
        for field, value in values.items():
            setattr(project, field, value)
        project.save(update_fields=values)
    return JsonResponse(serialize(project, PROJECT_OUTPUT))


@endpoint("GET", "POST")
@atomic_write
def members(request, project_id):
    project = find_record(visible_projects(request.user), project_id)
    if request.method == "GET":
        query(request)
        return page(
            request,
            project.memberships.select_related("user", "project"),
            member_data,
        )
    require_owner(project, request.user)
    require_active(project)
    data = body(request, {"username"}, {"username"})
    username = data["username"]
    if not isinstance(username, str) or not 3 <= len(username) <= 30:
        raise APIError("invalid_value")
    user = get_user_model().objects.filter(username=username).first()
    if user is None:
        raise APIError("user_not_found", 404)
    membership, created = Membership.objects.get_or_create(
        project=project, user=user,
    )
    if not created:
        raise APIError("membership_exists", 409)
    return JsonResponse(member_data(membership), status=201)


@endpoint("DELETE")
@atomic_write
def member_detail(request, project_id, user_id):
    project = find_record(visible_projects(request.user), project_id)
    require_owner(project, request.user)
    require_active(project)
    if user_id == project.owner_id:
        raise APIError("owner_required", 409)
    if not 1 <= user_id <= MAX_DATABASE_ID:
        raise APIError("not_found", 404)
    membership = project.memberships.filter(user_id=user_id).first()
    if membership is None:
        raise APIError("not_found", 404)
    if project.tasks.filter(assignee_id=user_id).exists():
        raise APIError("member_in_use", 409)
    membership.delete()
    return no_content()


@endpoint("GET", "POST")
@atomic_write
def tasks(request, project_id):
    project = find_record(visible_projects(request.user), project_id)
    if request.method == "GET":
        records = filtered_tasks(request, project.tasks.all())
        return page(
            request, records, lambda item: serialize(item, TASK_OUTPUT),
        )
    require_active(project)
    values = task_values(body(request, TASK_FIELDS, {"title"}), project)
    task = project.tasks.create(reporter=request.user, **values)
    task.events.create(
        actor=request.user, kind=HistoryEvent.Kind.CREATED, data={},
    )
    return JsonResponse(serialize(task, TASK_OUTPUT), status=201)


@endpoint("GET")
def summary(request, project_id):
    project = find_record(visible_projects(request.user), project_id)
    if request.GET:
        raise APIError("invalid_query")
    counts = project.tasks.aggregate(
        overdue=Count("id", filter=overdue_tasks()),
        **{
            status: Count("id", filter=Q(status=status))
            for status in Task.Status.values
        },
    )
    overdue = counts.pop("overdue")
    return JsonResponse({
        "total": sum(counts.values()),
        "by_status": counts,
        "overdue": overdue,
    })


@endpoint("GET", "PATCH", "DELETE")
@atomic_write
def task_detail(request, task_id):
    task = visible_task(request.user, task_id)
    if request.method == "DELETE":
        if task.reporter_id != request.user.pk:
            require_owner(task.project, request.user)
        require_active(task.project)
        task.delete()
        return no_content()
    if request.method == "PATCH":
        require_active(task.project)
        values = task_values(patch_body(request, TASK_FIELDS), task.project)
        changes = {}
        for field, value in values.items():
            previous = getattr(task, field)
            if previous != value:
                changes[field] = {
                    "old": json_value(previous),
                    "new": json_value(value),
                }
                setattr(task, field, value)
        if changes:
            task.save(update_fields=[*changes, "updated_at"])
            task.events.create(
                actor=request.user,
                kind=HistoryEvent.Kind.UPDATED,
                data={"changes": changes},
            )
    return JsonResponse(serialize(task, TASK_OUTPUT))


@endpoint("POST")
@atomic_write
def transition(request, task_id):
    task = visible_task(request.user, task_id)
    require_active(task.project)
    status = body(request, {"status"}, {"status"})["status"]
    if status not in Task.Status.values:
        raise APIError("invalid_value")
    if status not in TRANSITIONS[task.status]:
        raise APIError("invalid_transition", 409)
    previous = task.status
    task.status = status
    task.save(update_fields=["status", "updated_at"])
    task.events.create(
        actor=request.user,
        kind=HistoryEvent.Kind.TRANSITIONED,
        data={"from": previous, "to": status},
    )
    return JsonResponse(serialize(task, TASK_OUTPUT))


@endpoint("GET", "POST")
@atomic_write
def comments(request, task_id):
    task = visible_task(request.user, task_id)
    if request.method == "GET":
        query(request)
        return page(
            request,
            task.comments.all(),
            lambda item: serialize(item, COMMENT_OUTPUT),
        )
    require_active(task.project)
    value = text(body(request, {"text"}, {"text"})["text"], 2000)
    comment = task.comments.create(author=request.user, text=value)
    task.events.create(
        actor=request.user,
        kind=HistoryEvent.Kind.COMMENTED,
        data={"comment_id": comment.pk},
    )
    return JsonResponse(serialize(comment, COMMENT_OUTPUT), status=201)


@endpoint("GET")
def history(request, task_id):
    task = visible_task(request.user, task_id)
    query(request)
    return page(
        request,
        task.events.all(),
        lambda item: serialize(item, HISTORY_OUTPUT),
    )
