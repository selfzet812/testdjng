import csv
import platform
import socket
from datetime import date, datetime, timedelta, timezone

import django
from django.contrib import messages
from django.db import DatabaseError, InterfaceError, connection
from django.db.models import Count, F, Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST

from .models import Project, Task

APP_VERSION = "v3.0"
APP_VERSION_BADGE = "v3.0 • GitOps"

SORT_CHOICES = (
    ("priority", "По приоритету"),
    ("due_date", "По дедлайну"),
    ("estimate", "По оценке (ч)"),
    ("newest", "Сначала новые"),
)


@require_GET
def health_check(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        return JsonResponse({"status": "ok"}, status=200)
    except (DatabaseError, InterfaceError):
        return JsonResponse({"status": "error"}, status=503)


@require_GET
def app_info(request):
    return JsonResponse(
        {
            "app": "FlowBoard",
            "version": APP_VERSION,
            "badge": APP_VERSION_BADGE,
            "pod_name": socket.gethostname(),
            "django_version": django.get_version(),
            "python_version": platform.python_version(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
        status=200,
    )


def _compute_board_stats() -> dict:
    today = date.today()
    all_tasks = Task.objects.all()
    total_count = all_tasks.count()
    todo_count = all_tasks.filter(status=Task.Status.TODO).count()
    in_progress_count = all_tasks.filter(status=Task.Status.IN_PROGRESS).count()
    review_count = all_tasks.filter(status=Task.Status.REVIEW).count()
    done_count = all_tasks.filter(status=Task.Status.DONE).count()
    critical_count = (
        all_tasks.filter(priority=Task.Priority.CRITICAL)
        .exclude(status=Task.Status.DONE)
        .count()
    )
    overdue_count = (
        all_tasks.filter(due_date__lt=today)
        .exclude(status=Task.Status.DONE)
        .count()
    )
    total_hours = all_tasks.aggregate(total=Sum("estimate_hours"))["total"] or 0
    done_hours = (
        all_tasks.filter(status=Task.Status.DONE).aggregate(total=Sum("estimate_hours"))["total"]
        or 0
    )
    completion_rate = int((done_count / total_count) * 100) if total_count else 0

    def _pct(count: int) -> int:
        return round((count / total_count) * 100) if total_count else 0

    return {
        "total": total_count,
        "todo": todo_count,
        "in_progress": in_progress_count,
        "review": review_count,
        "done": done_count,
        "critical": critical_count,
        "overdue": overdue_count,
        "total_hours": total_hours,
        "done_hours": done_hours,
        "completion_rate": completion_rate,
        "pct_todo": _pct(todo_count),
        "pct_in_progress": _pct(in_progress_count),
        "pct_review": _pct(review_count),
        "pct_done": _pct(done_count),
    }


def _get_filtered_tasks(request):
    selected_project_id = request.GET.get("project", "").strip()
    selected_priority = request.GET.get("priority", "").strip()
    search_query = request.GET.get("q", "").strip()
    selected_sort = request.GET.get("sort", "priority").strip()
    only_overdue = request.GET.get("overdue") == "1"

    if selected_sort not in dict(SORT_CHOICES):
        selected_sort = "priority"

    tasks_qs = Task.objects.select_related("project").all()

    selected_project = None
    if selected_project_id.isdigit():
        selected_project = Project.objects.filter(
            id=int(selected_project_id), is_archived=False
        ).first()
        if selected_project:
            tasks_qs = tasks_qs.filter(project=selected_project)

    if selected_priority in dict(Task.Priority.choices):
        tasks_qs = tasks_qs.filter(priority=selected_priority)
    else:
        selected_priority = ""

    if search_query:
        tasks_qs = tasks_qs.filter(
            Q(title__icontains=search_query)
            | Q(description__icontains=search_query)
            | Q(tag__icontains=search_query)
        )

    if only_overdue:
        tasks_qs = tasks_qs.filter(due_date__lt=date.today()).exclude(status=Task.Status.DONE)

    if selected_sort == "due_date":
        tasks_qs = tasks_qs.order_by(F("due_date").asc(nulls_last=True), "-created_at")
    elif selected_sort == "estimate":
        tasks_qs = tasks_qs.order_by("-estimate_hours", "-created_at")
    elif selected_sort == "newest":
        tasks_qs = tasks_qs.order_by("-created_at")

    filters = {
        "selected_project": selected_project,
        "selected_priority": selected_priority,
        "search_query": search_query,
        "selected_sort": selected_sort,
        "only_overdue": only_overdue,
    }
    return tasks_qs, filters


def _parse_task_payload(post_data) -> dict:
    title = post_data.get("title", "").strip()
    description = post_data.get("description", "").strip()
    project_id = post_data.get("project", "").strip()
    status = post_data.get("status", Task.Status.TODO)
    priority = post_data.get("priority", Task.Priority.MEDIUM)
    tag = post_data.get("tag", "Feature").strip() or "Feature"
    due_date_raw = post_data.get("due_date", "").strip()
    estimate_raw = post_data.get("estimate_hours", "2").strip()

    project = (
        Project.objects.filter(id=int(project_id), is_archived=False).first()
        if project_id.isdigit()
        else None
    )

    try:
        estimate_hours = max(1, min(200, int(estimate_raw)))
    except ValueError:
        estimate_hours = 2

    due_date = None
    if due_date_raw:
        try:
            due_date = date.fromisoformat(due_date_raw)
        except ValueError:
            due_date = None

    return {
        "title": title[:200],
        "description": description,
        "project": project,
        "status": status if status in dict(Task.Status.choices) else Task.Status.TODO,
        "priority": priority if priority in dict(Task.Priority.choices) else Task.Priority.MEDIUM,
        "tag": tag[:50],
        "due_date": due_date,
        "estimate_hours": estimate_hours,
    }


def dashboard(request):
    projects = Project.objects.filter(is_archived=False).annotate(
        total_tasks=Count("tasks"),
        done_tasks=Count("tasks", filter=Q(tasks__status=Task.Status.DONE)),
    )

    tasks_qs, filters = _get_filtered_tasks(request)
    tasks_list = list(tasks_qs)

    column_defs = [
        (Task.Status.TODO, "К выполнению", "slate", "bg-slate-400"),
        (Task.Status.IN_PROGRESS, "В работе", "indigo", "bg-indigo-400"),
        (Task.Status.REVIEW, "На проверке", "amber", "bg-amber-400"),
        (Task.Status.DONE, "Готово", "emerald", "bg-emerald-400"),
    ]
    columns = []
    for status_key, label, accent, dot in column_defs:
        col_tasks = [t for t in tasks_list if t.status == status_key]
        columns.append(
            {
                "key": status_key,
                "label": label,
                "accent": accent,
                "dot": dot,
                "tasks": col_tasks,
                "hours": sum(t.estimate_hours for t in col_tasks),
            }
        )

    has_active_filters = bool(
        filters["selected_project"]
        or filters["selected_priority"]
        or filters["search_query"]
        or filters["only_overdue"]
        or filters["selected_sort"] != "priority"
    )

    context = {
        "projects": projects,
        **filters,
        "has_active_filters": has_active_filters,
        "filtered_count": len(tasks_list),
        "columns": columns,
        "status_choices": Task.Status.choices,
        "priority_choices": Task.Priority.choices,
        "sort_choices": SORT_CHOICES,
        "color_choices": Project.COLOR_CHOICES,
        "app_version": APP_VERSION_BADGE,
        "app_release": APP_VERSION,
        "pod_name": socket.gethostname(),
        "django_version": django.get_version(),
        "python_version": platform.python_version(),
        "stats": _compute_board_stats(),
    }
    return render(request, "board/dashboard.html", context)


@require_POST
def create_project(request):
    name = request.POST.get("name", "").strip()
    description = request.POST.get("description", "").strip()
    color = request.POST.get("color", "indigo")

    if not name:
        messages.error(request, "Укажите название проекта.")
        return redirect("board:dashboard")

    project = Project.objects.create(
        name=name[:120],
        description=description,
        color=color if color in dict(Project.COLOR_CHOICES) else "indigo",
    )
    messages.success(request, f"Проект «{project.name}» создан.")
    return redirect(f"/?project={project.id}")


@require_POST
def archive_project(request, project_id: int):
    project = get_object_or_404(Project, id=project_id)
    project.is_archived = True
    project.save(update_fields=["is_archived", "updated_at"])
    messages.info(request, f"Проект «{project.name}» перемещён в архив.")
    return redirect("board:dashboard")


@require_POST
def create_task(request):
    payload = _parse_task_payload(request.POST)
    if not payload["title"]:
        messages.error(request, "Название задачи не может быть пустым.")
        return redirect("board:dashboard")

    Task.objects.create(**payload)
    messages.success(request, f"Задача «{payload['title']}» добавлена.")
    project = payload["project"]
    redirect_url = f"/?project={project.id}" if project else "/"
    return redirect(redirect_url)


@require_POST
def edit_task(request, task_id: int):
    task = get_object_or_404(Task, id=task_id)
    payload = _parse_task_payload(request.POST)
    if not payload["title"]:
        messages.error(request, "Название задачи не может быть пустым.")
        return redirect(request.META.get("HTTP_REFERER") or "/")

    for attr, value in payload.items():
        setattr(task, attr, value)
    task.save()
    messages.success(request, f"Задача «{task.title}» обновлена.")
    next_url = request.POST.get("next") or request.META.get("HTTP_REFERER") or "/"
    return redirect(next_url)


@require_POST
def update_task_status(request, task_id: int):
    task = get_object_or_404(Task, id=task_id)
    new_status = request.POST.get("status")
    wants_json = (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in request.headers.get("Accept", "")
    )

    if new_status not in dict(Task.Status.choices):
        if wants_json:
            return JsonResponse({"ok": False, "error": "Некорректный статус."}, status=400)
        return redirect(request.POST.get("next") or request.META.get("HTTP_REFERER") or "/")

    task.status = new_status
    task.save(update_fields=["status", "updated_at"])

    if wants_json:
        return JsonResponse(
            {
                "ok": True,
                "task_id": task.id,
                "status": task.status,
                "status_label": task.get_status_display(),
                "estimate_hours": task.estimate_hours,
                "is_overdue": task.is_overdue,
                "stats": _compute_board_stats(),
            }
        )

    next_url = request.POST.get("next") or request.META.get("HTTP_REFERER") or "/"
    return redirect(next_url)


@require_POST
def delete_task(request, task_id: int):
    task = get_object_or_404(Task, id=task_id)
    title = task.title
    task.delete()
    messages.info(request, f"Задача «{title}» удалена.")
    next_url = request.POST.get("next") or request.META.get("HTTP_REFERER") or "/"
    return redirect(next_url)


@require_GET
def export_tasks_csv(request):
    tasks_qs, _ = _get_filtered_tasks(request)
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="flowboard-tasks-v3.csv"'
    response.write("\ufeff")

    writer = csv.writer(response)
    writer.writerow(
        [
            "ID",
            "Заголовок",
            "Проект",
            "Статус",
            "Приоритет",
            "Тег",
            "Оценка (ч)",
            "Дедлайн",
            "Просрочено",
            "Создано",
        ]
    )
    for task in tasks_qs:
        writer.writerow(
            [
                task.id,
                task.title,
                task.project.name if task.project else "Без проекта",
                task.get_status_display(),
                task.get_priority_display(),
                task.tag,
                task.estimate_hours,
                task.due_date_iso,
                "Да" if task.is_overdue else "Нет",
                task.created_at.strftime("%Y-%m-%d %H:%M") if task.created_at else "",
            ]
        )
    return response


@require_GET
def export_tasks_json(request):
    tasks_qs, _ = _get_filtered_tasks(request)
    tasks_list = list(tasks_qs)
    payload = {
        "app": "FlowBoard",
        "version": APP_VERSION,
        "pod_name": socket.gethostname(),
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "count": len(tasks_list),
        "total_hours": sum(t.estimate_hours for t in tasks_list),
        "tasks": [
            {
                "id": t.id,
                "title": t.title,
                "description": t.description,
                "project": t.project.name if t.project else None,
                "status": t.status,
                "status_label": t.get_status_display(),
                "priority": t.priority,
                "priority_label": t.get_priority_display(),
                "tag": t.tag,
                "estimate_hours": t.estimate_hours,
                "due_date": t.due_date_iso or None,
                "is_overdue": t.is_overdue,
            }
            for t in tasks_list
        ],
    }
    response = JsonResponse(
        payload,
        json_dumps_params={"ensure_ascii": False, "indent": 2},
    )
    response["Content-Disposition"] = 'attachment; filename="flowboard-tasks-v3.json"'
    return response


@require_POST
def seed_demo_data(request):
    if Project.objects.exists() or Task.objects.exists():
        messages.info(request, "Демо-данные уже существуют или база не пуста.")
        return redirect("board:dashboard")

    today = date.today()

    p_backend = Project.objects.create(
        name="Platform Core API",
        description="Микросервисы, PostgreSQL схема и GitOps деплой",
        color="indigo",
    )
    p_design = Project.objects.create(
        name="UI Design System 3.0",
        description="Drag & Drop Канбан, Bento-аналитика спринта и тёмная тема v3",
        color="violet",
    )
    p_growth = Project.objects.create(
        name="AI Analytics Module",
        description="Предиктивная аналитика, дедлайны и отчёты в реальном времени",
        color="emerald",
    )

    demo_tasks = [
        Task(
            project=p_backend,
            title="Настроить подключение к PostgreSQL через ENV",
            description="Поддержка DATABASE_URL и POSTGRES_* переменных окружения без хардкода.",
            status=Task.Status.DONE,
            priority=Task.Priority.HIGH,
            tag="Database",
            due_date=today - timedelta(days=2),
            estimate_hours=3,
        ),
        Task(
            project=p_backend,
            title="Добавить индекс и оптимизировать выборку задач",
            description="Использовать select_related и агрегацию на уровне базы данных.",
            status=Task.Status.IN_PROGRESS,
            priority=Task.Priority.CRITICAL,
            tag="Backend",
            due_date=today - timedelta(days=1),
            estimate_hours=5,
        ),
        Task(
            project=p_design,
            title="Интерактивный Drag-and-Drop Канбан и редактирование задач",
            description="Мгновенное перемещение карточек между колонками в релизе v3.0.",
            status=Task.Status.DONE,
            priority=Task.Priority.HIGH,
            tag="UI/UX",
            due_date=today,
            estimate_hours=4,
        ),
        Task(
            project=p_design,
            title="Контроль дедлайнов и индикатор прогресса спринта",
            description="Подсветка просроченных задач и мультисегментная шкала статусов.",
            status=Task.Status.REVIEW,
            priority=Task.Priority.MEDIUM,
            tag="Frontend",
            due_date=today + timedelta(days=1),
            estimate_hours=3,
        ),
        Task(
            project=p_growth,
            title="GitOps телеметрия пода и диагностика релиза v3.0",
            description="Проверка версии релиза, имени пода и статуса через /api/info/.",
            status=Task.Status.IN_PROGRESS,
            priority=Task.Priority.HIGH,
            tag="GitOps",
            due_date=today,
            estimate_hours=4,
        ),
        Task(
            project=p_growth,
            title="Экспорт отчетов по спринтам в CSV / JSON",
            description="Генерация сводной статистики с учетом активных фильтров доски.",
            status=Task.Status.DONE,
            priority=Task.Priority.MEDIUM,
            tag="Feature",
            due_date=today + timedelta(days=3),
            estimate_hours=4,
        ),
        Task(
            project=p_backend,
            title="Спроектировать модель комментариев и логов активности",
            description="Следующий шаг для расширения проекта новыми Django миграциями.",
            status=Task.Status.TODO,
            priority=Task.Priority.LOW,
            tag="Architecture",
            due_date=today + timedelta(days=5),
            estimate_hours=6,
        ),
    ]
    Task.objects.bulk_create(demo_tasks)
    messages.success(request, "Демо-проекты и задачи FlowBoard v3.0 успешно загружены!")
    return redirect("board:dashboard")
