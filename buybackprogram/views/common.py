from django.contrib.auth.decorators import login_required, permission_required
from django.db.models import F, Q
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils.html import format_html
from eve_sde.models import ItemMarketGroup, ItemType, SolarSystem

from allianceauth.services.hooks import get_extension_logger

from buybackprogram.forms import UserSettingsForm
from buybackprogram.models import Faq, Program, UserSettings
from buybackprogram.utils import messages_plus

logger = get_extension_logger(__name__)


@login_required
@permission_required("buybackprogram.basic_access")
def index(request):
    user_groups = request.user.groups.all()

    logger.debug("User %s has groups: %s" % (request.user, user_groups))

    user_state = [request.user.profile.state]

    logger.debug("User %s state is : %s" % (request.user, user_state))

    UserSettings.objects.get_or_create(user=request.user)

    program = (
        Program.objects.filter(
            Q(restricted_to_group__in=request.user.groups.all())
            | Q(restricted_to_group__isnull=True)
            | Q(owner__user=request.user)
        )
        .filter(
            Q(restricted_to_state=request.user.profile.state)
            | Q(restricted_to_state__isnull=True)
            | Q(owner__user=request.user)
        )
        .distinct()
    )

    context = {"programs": program}

    return render(request, "buybackprogram/index.html", context)


@login_required
@permission_required("buybackprogram.basic_access")
def faq(request):
    faq = Faq.objects.all()

    context = {
        "faqs": faq,
    }

    return render(request, "buybackprogram/faq.html", context)


@login_required
@permission_required("buybackprogram.manage_programs")
def item_autocomplete(request):
    items = ItemType.objects.filter(published=True).exclude(group__category__id=9)

    q = request.GET.get("q", None)

    if q is not None:
        items = items.filter(name__icontains=q)

    items = items.annotate(
        value=F("id"),
        text=F("name"),
    ).values(
        "value", "text"
    )[:50]

    return JsonResponse(list(items), safe=False)


@login_required
@permission_required("buybackprogram.manage_programs")
def solarsystem_autocomplete(request):
    items = SolarSystem.objects.all()

    q = request.GET.get("q", None)

    if q is not None:
        items = items.filter(name__icontains=q)

    items = items.annotate(
        value=F("id"),
        text=F("name"),
    ).values(
        "value", "text"
    )[:50]

    return JsonResponse(list(items), safe=False)


@login_required
@permission_required("buybackprogram.manage_programs")
def marketgroup_autocomplete(request):
    items = ItemMarketGroup.objects.select_related("parent_group__parent_group").all()

    q = request.GET.get("q", None)

    if q is not None:
        items = items.filter(name__icontains=q)

    results = []
    for group in items[:50]:
        parts = []
        if group.parent_group is not None:
            if group.parent_group.parent_group is not None:
                parts.append(group.parent_group.parent_group.name)
            parts.append(group.parent_group.name)
        parts.append(group.name)
        results.append({"value": group.id, "text": " -> ".join(parts)})

    return JsonResponse(results, safe=False)


@login_required
@permission_required("buybackprogram.basic_access")
def user_settings_edit(request):
    user_settings, _ = UserSettings.objects.get_or_create(user=request.user)

    if request.method != "POST":
        user_settings_form = UserSettingsForm(instance=user_settings)
    else:
        user_settings_form = UserSettingsForm(request.POST, instance=user_settings)

        # check whether it's valid:
        if user_settings_form.is_valid():
            # user_settings.user = request.user
            user_settings.disable_notifications = user_settings_form.cleaned_data[
                "disable_notifications"
            ]
            user_settings.save()

            if user_settings.disable_notifications:
                messages_plus.success(
                    request,
                    format_html(
                        "Discord notifications <strong>{}</strong>",
                        "disabled",
                    ),
                )
            else:
                messages_plus.success(
                    request,
                    format_html(
                        "Discord notifications <strong>{}</strong>",
                        "enabled",
                    ),
                )

            return redirect("buybackprogram:index")

    context = {
        "form": user_settings_form,
    }

    return render(request, "buybackprogram/user_settings.html", context)
