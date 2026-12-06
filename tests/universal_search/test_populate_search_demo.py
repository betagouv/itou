"""The demo data of the universal search: data·inclusion's open data export, La plateforme's public employers."""

import datetime
import gzip
import io
import json

import httpx
import pytest
from django.core.management import call_command

from itou.companies.enums import CompanySource
from itou.companies.models import Company
from itou.insertion.models import Service
from itou.universal_search.management.commands.populate_search_demo import DUMP_URL, EMPLOYERS_URL, download, items_of
from itou.universal_search.models import Organization
from itou.utils import constants as global_constants
from itou.utils.enums import ItouEnvironment
from tests.cities.factories import create_city_vannes
from tests.jobs.factories import create_test_romes_and_appellations


REFERENCES = {
    "thematiques": ["mobilite--acceder-a-un-vehicule"],
    "modes-accueil": ["en-presentiel"],
    "frais": ["gratuit"],
    "publics": ["jeunes"],
    "types-services": ["formation"],
    "modes-mobilisation": [],
    "personnes-mobilisatrices": [],
    "reseaux-porteurs": [],
}
PLACE = {
    "adresse": "1 rue du Port", "complement_adresse": None, "code_postal": "56000", "commune": "Vannes",
    "code_insee": "56260", "latitude": 47.65, "longitude": -2.76, "date_maj": 1793491200000,
}  # fmt: skip


def open_data(tmp_path):
    structure = PLACE | {
        "id": "dora--structure", "source": "dora", "lien_source": None, "siret": None, "nom": "Garage solidaire",
        "description": None, "site_web": None, "courriel": None, "telephone": None, "horaires_accueil": None,
        "accessibilite_lieu": None, "reseaux_porteurs": [],
    }  # fmt: skip
    service = PLACE | {
        "id": "dora--service", "structure_id": "dora--structure", "source": "dora", "lien_source": None,
        "nom": "Réparer sa voiture", "description": None, "type": "formation", "frais": "gratuit",
        "frais_precisions": None, "publics_precisions": None, "conditions_acces": None, "zone_eligibilite": ["56"],
        "lien_mobilisation": None, "mobilisation_precisions": None, "horaires_accueil": None,
        "contact_nom_prenom": None, "courriel": None, "telephone": None, "score_qualite": 0.7,
        "thematiques": ["mobilite--acceder-a-un-vehicule"], "publics": ["jeunes"], "modes_accueil": ["en-presentiel"],
        "modes_mobilisation": [], "mobilisable_par": [],
    }  # fmt: skip
    (tmp_path / "structures.json").write_text(json.dumps([structure]))
    (tmp_path / "services.json").write_text(json.dumps([service]))


def employer(department):
    if department != "56":
        return []
    return [
        {
            "siret": "12345678900012", "type": "ACI", "raison_sociale": "ATELIER VELO", "enseigne": "Vélo Vannes",
            "telephone": "", "courriel": "", "site_web": "", "description": "", "bloque_candidatures": False,
            "addresse_ligne_1": "1 rue du Port", "addresse_ligne_2": "", "code_postal": "56000", "ville": "Vannes",
            "departement": "56",
            "postes": [{"rome": "Magasinage et préparation de commandes (N1103)", "recrutement_ouvert": "True",
                        "description": "", "appellation_modifiee": "Agent de magasinage", "nombre_postes_ouverts": 2,
                        "profil_recherche": ""}],
        }
    ]  # fmt: skip


def test_the_services_of_the_open_data_export_are_imported(tmp_path, respx_mock):
    create_city_vannes()
    open_data(tmp_path)
    for kind, values in REFERENCES.items():
        respx_mock.get(f"{global_constants.API_DATA_INCLUSION_BASE_URL}/api/v1/doc/{kind}").respond(
            json=[{"value": value, "label": value, "description": None} for value in values]
        )
    call_command("populate_search_demo", "services", open_data_dir=tmp_path)
    service = Service.objects.get(uid="dora--service")
    assert (service.structure.name, service.fee.value, service.city) == ("Garage solidaire", "gratuit", "Vannes")
    assert list(service.thematics.values_list("value", flat=True)) == ["mobilite--acceder-a-un-vehicule"]
    assert service.updated_on == datetime.date(2026, 11, 1)


def test_the_employers_of_the_public_api_are_imported_with_their_jobs(respx_mock, mocker):
    mocker.patch("itou.universal_search.management.commands.populate_search_demo.time.sleep")
    vannes = create_city_vannes()
    create_test_romes_and_appellations(["N1103"])
    respx_mock.get(EMPLOYERS_URL).mock(
        side_effect=lambda request: httpx.Response(200, json={"results": employer(request.url.params["departement"])})
    )
    call_command("populate_search_demo", "employers")
    company = Company.objects.get(siret="12345678900012")
    assert (company.source, company.insee_city, company.coords) == (CompanySource.STAFF_CREATED, vannes, vannes.coords)
    job = company.job_description_through.get()
    assert (job.custom_name, job.appellation.rome_id, job.open_positions) == ("Agent de magasinage", "N1103", 2)
    assert Organization.objects.filter(id=f"siae:{company.pk}").exists()


def test_the_demo_data_never_go_into_production(settings):
    settings.ITOU_ENVIRONMENT = ItouEnvironment.PROD
    with pytest.raises(RuntimeError):
        call_command("populate_search_demo", "employers")


def test_the_export_is_read_one_object_at_a_time_even_when_a_read_cuts_an_object(tmp_path, mocker):
    mocker.patch("itou.universal_search.management.commands.populate_search_demo.READ_SIZE", 7)
    items = [{"id": f"dora--{n}", "nom": "Aide [au] permis, à Vannes"} for n in range(5)]
    (tmp_path / "items.json").write_text(json.dumps(items, indent=1, ensure_ascii=False))
    assert list(items_of(tmp_path / "items.json")) == items


def test_a_download_cut_by_the_network_resumes_where_it_stopped(tmp_path, respx_mock):
    path = tmp_path / "services.json"
    path.write_bytes(b"[1, 2")
    route = respx_mock.get("https://static.example/services.json").mock(
        side_effect=[httpx.RemoteProtocolError("cut"), httpx.Response(206, content=b", 3]")]
    )
    download("https://static.example/services.json", path)
    assert path.read_bytes() == b"[1, 2, 3]"
    assert route.calls[-1].request.headers["Range"] == "bytes=5-"


def test_a_server_that_cannot_resume_sends_the_whole_file_again(tmp_path, respx_mock):
    path = tmp_path / "services.json"
    path.write_bytes(b"[1, 2")
    respx_mock.get("https://static.example/services.json").respond(200, content=b"[1, 2, 3]")
    download("https://static.example/services.json", path)
    assert path.read_bytes() == b"[1, 2, 3]"


def test_the_dump_is_loaded_with_psql_then_the_index_rebuilt(mocker, respx_mock):
    sql = b"TRUNCATE insertion_service CASCADE;\n"
    respx_mock.get(DUMP_URL).respond(200, content=gzip.compress(sql))
    psql = mocker.patch("subprocess.Popen")
    psql.return_value.stderr.read.return_value = b""
    psql.return_value.wait.return_value = 0
    stdin = psql.return_value.stdin = io.BytesIO()
    stdin.close = lambda: None
    rebuild = mocker.patch("itou.universal_search.index.rebuild")
    call_command("populate_search_demo", "dump")
    args = psql.call_args.args[0]
    assert args[0] == "psql" and args[args.index("--file") + 1] == "-"
    assert stdin.getvalue() == sql
    rebuild.assert_called_once_with()
