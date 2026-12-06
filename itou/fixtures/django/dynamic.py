from itou.companies import fixtures as companies_fixtures
from itou.geiq_assessments import fixtures as geiq_assessments_fixtures
from itou.insertion import fixtures as insertion_fixtures
from itou.siae_evaluations import fixtures as siae_evaluations_fixtures
from itou.universal_search import index as universal_search_index


def load_dynamic():
    siae_evaluations_fixtures.load_data()
    geiq_assessments_fixtures.update_campaign_dates()
    insertion_fixtures.update_orientation_dates()
    insertion_fixtures.build_service_search_index()
    companies_fixtures.update_contract_end_dates()
    universal_search_index.rebuild()
