"""Fill a local or review database with the public data the universal search reads: the services of data·inclusion
(its open data export) and La plateforme's employers with their jobs (its public API). Never in production."""

import datetime
import gzip
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import time

import httpx
from django.conf import settings
from django.db import connection, transaction
from rapidfuzz import fuzz

from itou.cities.models import City
from itou.common_apps.address.departments import DEPARTMENTS
from itou.companies.enums import CompanySource
from itou.companies.models import Company, JobDescription
from itou.insertion.management.commands import import_structures_and_services
from itou.insertion.models import (
    GenericReferenceItem,
    GenericReferenceItemKind,
    GenericReferenceItemSource,
    Service,
)
from itou.jobs.models import Appellation
from itou.universal_search import index
from itou.universal_search.text import normalize
from itou.utils import constants as global_constants
from itou.utils.apis.data_inclusion import DataInclusionApiPaginatedResponse
from itou.utils.command import BaseCommand
from itou.utils.enums import ItouEnvironment


# data·inclusion's "Référentiel de l'offre d'insertion sociale et professionnelle", under the Licence Ouverte
DATASET_URL = "https://www.data.gouv.fr/api/1/datasets/6233723c2c1e4a54af2f6b2d/"
# The data·inclusion tables of a database filled by this command, emptied then loaded at once (public data only)
DUMP_URL = "https://staging.statistiques.inclusion.gouv.fr/xp-unisearch/insertion.sql.gz"
EMPLOYERS_URL = "https://emplois.inclusion.beta.gouv.fr/api/v1/siaes/"
# Why: the public API allows 12 anonymous calls a minute
EMPLOYERS_PAUSE_SECONDS = 5


def as_api(item):
    """An item of the export as the API gives it: the export dates it in milliseconds since 1970."""
    day = datetime.datetime.fromtimestamp(item["date_maj"] / 1000, datetime.UTC).date()
    return item | {"date_maj": day.isoformat()}


# Between the objects of a JSON array: its opening bracket, commas, spaces.
SEPARATORS = re.compile(r"[\s,\[]*")
READ_SIZE = 1 << 20


def items_of(path):
    """The objects of a JSON array file, one at a time: the whole export does not fit in a small instance."""
    decoder, buffer, position = json.JSONDecoder(), "", 0
    with open(path, encoding="utf-8") as file:
        while True:
            position = SEPARATORS.match(buffer, position).end()
            if buffer.startswith("]", position):
                return
            try:
                item, position = decoder.raw_decode(buffer, position)
            except json.JSONDecodeError:
                chunk = file.read(READ_SIZE)
                if not chunk:
                    raise
                buffer, position = buffer[position:] + chunk, 0
                continue
            yield item


class OpenDataClient:
    """data·inclusion's API answered from its open data export, read as it goes; its reference lists are public on
    the API itself."""

    def __init__(self, structures_path, services_path):
        self.paths = {"structures": structures_path, "services": services_path}

    def page(self, kind, *, page, size, sources):
        # Why: the whole collection as one page, so that the export is read once and never held in memory
        items = (as_api(item) for item in items_of(self.paths[kind]) if item["source"] in sources)
        return DataInclusionApiPaginatedResponse(items=items, total=0, page=1, size=size, pages=1)

    def structures(self, **params):
        return self.page("structures", **params)

    def services(self, *, extra, **params):
        # Why: the export lacks the producers' own data that `extra` asks the API for (funding labels, forms)
        return self.page("services", **params)

    def sources(self):
        return [
            {"slug": slug, "nom": slug, "description": ""}
            for slug in sorted({item["source"] for item in items_of(self.paths["services"])})
        ]

    def doc(self, kind):
        url = f"{global_constants.API_DATA_INCLUSION_BASE_URL}/api/v1/doc/{kind}"
        return httpx.get(url, timeout=30).raise_for_status().json()


def download(url, path, attempts=5):
    """Download a large file, resuming where the connection broke: on a review app, it breaks mid-file."""
    for attempt in range(attempts):
        done = path.stat().st_size if path.exists() else 0
        headers = {"Range": f"bytes={done}-"} if done else {}
        try:
            with httpx.stream(
                "GET", url, headers=headers, timeout=httpx.Timeout(10, read=120), follow_redirects=True
            ) as response:
                response.raise_for_status()
                # Why: a server that cannot resume sends the whole file again
                with open(path, "ab" if response.status_code == 206 else "wb") as file:
                    for chunk in response.iter_bytes():
                        file.write(chunk)
            return
        except httpx.TransportError:
            if attempt == attempts - 1:
                raise


def open_data_files(directory):
    """The structures and services of the latest export, downloaded into `directory`."""
    resources = httpx.get(DATASET_URL, timeout=30).raise_for_status().json()["resources"]
    paths = {}
    for kind in ("structures", "services"):
        resource = next(r for r in resources if r["format"] == "json" and r["title"].startswith(f"{kind}-"))
        paths[kind] = pathlib.Path(directory) / f"{kind}.json"
        download(resource["url"], paths[kind])
    return paths


def appellation_of(rome_label, custom_name, appellations):
    """The appellation of a job the public API gives as 'Label (ROME code)' with the employer's own title."""
    candidates = appellations.get(rome_label.rsplit("(", 1)[-1].rstrip(")"), [])
    return max(candidates, key=lambda a: fuzz.token_set_ratio(normalize(custom_name), normalize(a.name)), default=None)


def city_of(data, cities_by_post_code):
    """The town of an employer from its postcode and town name."""
    candidates = cities_by_post_code.get(data["code_postal"], [])
    named = [c for c in candidates if normalize(c.name) == normalize(data["ville"])]
    return (named or candidates or [None])[0]


class Command(BaseCommand):
    # Why: each step commits on its own, so that its progress shows while the next one runs
    ATOMIC_HANDLE = False
    AUTO_TRIGGER_CONTEXT = False

    help = "Fill a local or review database with public services, employers and jobs for the universal search"

    def add_arguments(self, parser):
        parser.add_argument("steps", nargs="+", choices=["services", "employers", "dump"])
        parser.add_argument("--open-data-dir", help="Use the export already downloaded in this directory")

    def handle(self, *, steps, open_data_dir=None, **options):
        if settings.ITOU_ENVIRONMENT == ItouEnvironment.PROD:
            raise RuntimeError("Nope.")
        if "services" in steps:
            if open_data_dir:
                self.import_services(
                    pathlib.Path(open_data_dir) / "structures.json", pathlib.Path(open_data_dir) / "services.json"
                )
            else:
                with tempfile.TemporaryDirectory() as directory:
                    paths = open_data_files(directory)
                    self.import_services(paths["structures"], paths["services"])
        if "dump" in steps:
            self.load_dump()
        if "employers" in steps:
            self.import_employers()
        self.logger.info("Rebuilding the universal search index")
        index.rebuild()

    @transaction.atomic
    def import_services(self, structures_path, services_path):
        importer = import_structures_and_services.Command()
        client = OpenDataClient(structures_path, services_path)
        importer.import_data_inclusion_reference_data(client)
        sources = [source["slug"] for source in client.sources()]
        # Why: the export holds part of the sources; those of the fixtures it lacks are still referenced
        for slug in sources:
            GenericReferenceItem.objects.get_or_create(
                source=GenericReferenceItemSource.DATA_INCLUSION,
                kind=GenericReferenceItemKind.SOURCE,
                value=slug,
                defaults={"label": slug},
            )
        importer.import_structures(client, sources)
        importer.import_services(client, sources)
        Service.include_inactive.update_search_index()

    def load_dump(self):
        """The services of a filled database, loaded with psql: on a review app, faster and surer than the import."""
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "insertion.sql.gz"
            download(DUMP_URL, path)
            args, env = connection.client.settings_to_cmd_args_env(
                connection.settings_dict, ["-v", "ON_ERROR_STOP=1", "--quiet", "--file", "-"]
            )
            with gzip.open(path) as sql:
                psql = subprocess.Popen(
                    args, env={**os.environ, **(env or {})}, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )  # fmt: skip
                shutil.copyfileobj(sql, psql.stdin, 1 << 20)
                psql.stdin.close()
                errors = psql.stderr.read().decode()
                if psql.wait():
                    raise RuntimeError(f"psql: {errors[-500:]}")

    def employers_by_department(self):
        for department in DEPARTMENTS:
            response = httpx.get(EMPLOYERS_URL, params={"departement": department, "page_size": 1000}, timeout=60)
            yield response.raise_for_status().json()["results"]
            time.sleep(EMPLOYERS_PAUSE_SECONDS)

    def import_employers(self):
        cities_by_post_code = {}
        for city in City.objects.all():
            for post_code in city.post_codes:
                cities_by_post_code.setdefault(post_code, []).append(city)
        appellations = {}
        for appellation in Appellation.objects.all():
            appellations.setdefault(appellation.rome_id, []).append(appellation)
        employers, jobs = 0, 0
        for department in self.employers_by_department():
            with transaction.atomic():
                for data in department:
                    jobs += self.save_employer(data, cities_by_post_code, appellations)
                    employers += 1
        self.logger.info("Imported %d employers and %d jobs", employers, jobs)

    def save_employer(self, data, cities_by_post_code, appellations):
        """An employer of the public API and its jobs; returns how many jobs were saved."""
        jobs = 0
        city = city_of(data, cities_by_post_code)
        fields = {
            "name": data["raison_sociale"],
            "brand": data["enseigne"] or "",
            "phone": data["telephone"] or "",
            "email": data["courriel"] or "",
            "website": data["site_web"] or "",
            "description": data["description"] or "",
            "address_line_1": data["addresse_ligne_1"] or "",
            "address_line_2": data["addresse_ligne_2"] or "",
            "post_code": data["code_postal"] or "",
            "city": data["ville"] or "",
            "department": data["departement"] or "",
            "insee_city": city,
            "coords": city and city.coords,
            "block_job_applications": data["bloque_candidatures"],
        }
        company, _ = Company.unfiltered_objects.update_or_create(
            siret=data["siret"],
            kind=data["type"],
            defaults=fields,
            create_defaults=fields | {"source": CompanySource.STAFF_CREATED},
        )
        for job in data["postes"]:
            appellation = appellation_of(job["rome"], job["appellation_modifiee"], appellations)
            if appellation is None:
                continue
            JobDescription.objects.update_or_create(
                company=company,
                appellation=appellation,
                custom_name=job["appellation_modifiee"] or "",
                defaults={
                    "description": job["description"] or "",
                    "is_active": job["recrutement_ouvert"] == "True",
                    "open_positions": job["nombre_postes_ouverts"],
                    "profile_description": job["profil_recherche"] or "",
                },
            )
            jobs += 1
        return jobs
