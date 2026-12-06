from django.contrib.auth.decorators import login_required, permission_required
from django.db import transaction
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.html import format_html
from django.utils.translation import gettext_lazy
from esi.decorators import token_required

from allianceauth.authentication.models import CharacterOwnership
from allianceauth.eveonline.models import EveCharacter, EveCorporationInfo
from allianceauth.services.hooks import get_extension_logger

from buybackprogram.forms import LocationForm, ProgramForm
from buybackprogram.models import Location, Owner, Program
from buybackprogram.utils import messages_plus

logger = get_extension_logger(__name__)


@login_required
@permission_required("buybackprogram.manage_programs")
@token_required(
    scopes=[
        "esi-contracts.read_character_contracts.v1",
        "esi-contracts.read_corporation_contracts.v1",
        "esi-universe.read_structures.v1",
    ]
)
def setup(request, token):
    success = True
    token_char = EveCharacter.objects.get(character_id=token.character_id)

    try:
        owned_char = CharacterOwnership.objects.get(
            user=request.user, character=token_char
        )
    except CharacterOwnership.DoesNotExist:
        messages_plus.error(
            request,
            format_html(
                "{}",
                gettext_lazy(
                    "You can only use your main or alt characters "
                    "to add corporations. "
                    "However, character %(character)s is neither. "
                )
                % {
                    "character": format_html(
                        "<strong>{}</strong>", token_char.character_name
                    )
                },
            ),
        )
        success = False

    if success:
        try:
            corporation = EveCorporationInfo.objects.get(
                corporation_id=token_char.corporation_id
            )
        except EveCorporationInfo.DoesNotExist:
            corporation = EveCorporationInfo.objects.create_corporation(
                token_char.corporation_id
            )

        with transaction.atomic():
            owner, _ = Owner.objects.update_or_create(
                corporation=corporation, character=owned_char, user=request.user
            )

            owner.save()

        messages_plus.info(
            request,
            format_html(
                "{}",
                gettext_lazy(
                    "%(corporation)s has been added with %(character)s "
                    "as program manager. "
                )
                % {
                    "corporation": format_html(
                        "<strong>{}</strong>", owner.corporation
                    ),
                    "character": format_html(
                        "<strong>{}</strong>", owner.character.character.character_name
                    ),
                },
            ),
        )

    return redirect("buybackprogram:index")


@login_required
@permission_required("buybackprogram.manage_programs")
def program_add(request):
    form = ProgramForm(request.POST or None, user=request.user)

    if request.method == "POST" and form.is_valid():
        new_program = form.save()

        locations_str = ", ".join(
            loc.location_display_name for loc in new_program.location.all()
        )
        messages_plus.success(
            request,
            format_html(
                "New program created at <strong>{}</strong>",
                locations_str,
            ),
        )

        return HttpResponseRedirect(reverse("buybackprogram:index"))

    return render(request, "buybackprogram/program_add.html", {"form": form})


@login_required
@permission_required("buybackprogram.manage_programs")
def program_edit(request, program_pk):
    instance = get_object_or_404(Program, pk=program_pk)

    if instance.owner.user != request.user:
        messages_plus.error(
            request,
            gettext_lazy("You do not own this program and thus you can't edit it."),
        )
        return redirect("buybackprogram:index")

    if request.method == "POST":
        form = ProgramForm(request.POST, instance=instance, user=request.user)
        is_valid = form.is_valid()

        logger.debug(
            "Received POST request containing update program form, is valid: %s"
            % is_valid
        )

        if is_valid:
            updated_program = form.save()

            if updated_program.name:
                messages_plus.success(
                    request,
                    format_html(
                        "Program <strong>{}</strong> updated",
                        updated_program.name,
                    ),
                )
            else:
                messages_plus.success(
                    request,
                    gettext_lazy("Program updated"),
                )

            return HttpResponseRedirect(reverse("buybackprogram:index"))

    else:
        form = ProgramForm(instance=instance, user=request.user)

    context = {
        "program": instance,
        "form": form,
    }

    return render(request, "buybackprogram/program_edit.html", context)


@login_required
@permission_required("buybackprogram.manage_programs")
def location_add(request):
    locations = Location.objects.all()

    if request.method != "POST":
        form = LocationForm(user=request.user)
    else:
        try:
            solar_system_id = int(request.POST.get("eve_solar_system"))
        except (TypeError, ValueError):
            solar_system_id = None

        form = LocationForm(request.POST, value=solar_system_id, user=request.user)

        if form.is_valid():
            owner = Owner.objects.filter(user=request.user).first()
            if owner is None:
                messages_plus.error(
                    request,
                    gettext_lazy(
                        "You must complete Setup Manager before adding a location."
                    ),
                )
                return redirect("buybackprogram:index")

            eve_solar_system = form.cleaned_data["eve_solar_system"]
            name = form.cleaned_data["name"]
            structure_id = form.cleaned_data["structure_id"] or None

            location, created = Location.objects.update_or_create(
                eve_solar_system=eve_solar_system,
                name=name,
                structure_id=structure_id,
                owner=owner,
                defaults={
                    "eve_solar_system": eve_solar_system,
                    "name": name,
                    "structure_id": structure_id,
                    "owner": owner,
                },
            )

            if created:
                messages_plus.success(
                    request,
                    format_html(
                        "Added location for <strong>{}</strong> in system <strong>{}</strong>",
                        name,
                        eve_solar_system,
                    ),
                )

            return HttpResponseRedirect(request.path_info)

    context = {
        "locations": locations,
        "form": form,
    }

    return render(request, "buybackprogram/location_add.html", context)


@login_required
@permission_required("buybackprogram.manage_programs")
def location_remove(request, location_pk):
    location = get_object_or_404(Location, pk=location_pk)

    if location.owner and location.owner.user == request.user:
        location.delete()

        messages_plus.warning(
            request,
            format_html(
                "Deleted location <strong>{}</strong>. Any programs affiliated with this location has been removed as well.",
                location.eve_solar_system,
            ),
        )

    else:
        messages_plus.error(
            request,
            gettext_lazy(
                "You did not create this location and thus you can't delete it."
            ),
        )

    return redirect("buybackprogram:location_add")


@login_required
@permission_required("buybackprogram.manage_programs")
def program_remove(request, program_pk):
    program = get_object_or_404(Program, pk=program_pk)

    if program.owner.user == request.user:
        program.delete()

        messages_plus.warning(
            request,
            format_html(
                "Deleted program <strong>{}</strong>",
                program.name,
            ),
        )

    else:
        messages_plus.error(
            request,
            gettext_lazy("You do not own this program and thus you can't delete it."),
        )

    return redirect("buybackprogram:index")
