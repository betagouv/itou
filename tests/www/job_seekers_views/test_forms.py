from itou.companies.enums import ProSupportReportBarrier
from itou.www.job_seekers_views import forms as job_seekers_forms
from itou.www.job_seekers_views.forms import suggest_barriers
from tests.users.factories import JobSeekerFactory, JobSeekerProfileFactory, ProfessionalFactory


class TestCheckJobSeekerNirForm:
    def test_form_job_seeker_not_found(self):
        # This NIR is unique.
        nir = JobSeekerProfileFactory.build().nir
        form_data = {"nir": nir}
        form = job_seekers_forms.CheckJobSeekerNirForm(data=form_data)
        assert form.is_valid()
        assert form.job_seeker is None

    def test_form_job_seeker_found(self):
        # A job seeker with this NIR already exists.
        nir = "141062A78200555"
        job_seeker = JobSeekerFactory(jobseeker_profile__nir=nir)
        form_data = {"nir": job_seeker.jobseeker_profile.nir}
        form = job_seekers_forms.CheckJobSeekerNirForm(data=form_data)
        # A job seeker has been found.
        assert form.is_valid()
        assert form.job_seeker == job_seeker

        # NIR should be case insensitive.
        form_data = {"nir": job_seeker.jobseeker_profile.nir.lower()}
        form = job_seekers_forms.CheckJobSeekerNirForm(data=form_data)
        # A job seeker has been found.
        assert form.is_valid()
        assert form.job_seeker == job_seeker

    def test_form_not_valid(self):
        # Application sent by a job seeker whose NIR is already used by another account.
        existing_account = JobSeekerFactory(email="unlikely@random.tld")
        user = JobSeekerFactory()
        form_data = {"nir": existing_account.jobseeker_profile.nir}
        form = job_seekers_forms.CheckJobSeekerNirForm(job_seeker=user, data=form_data)
        assert not form.is_valid()
        error_msg = form.errors["nir"][0]
        assert "Ce numéro de sécurité sociale est déjà utilisé par un autre compte." in error_msg
        assert existing_account.email not in error_msg
        assert "u*******@r*****.t**" in error_msg

        existing_account = ProfessionalFactory()
        profile = JobSeekerProfileFactory(user=existing_account)  # This should not be possible
        form_data = {"nir": profile.nir}
        form = job_seekers_forms.CheckJobSeekerNirForm(data=form_data)
        assert not form.is_valid()
        assert (
            "Vous ne pouvez postuler pour cet utilisateur car ce numéro de sécurité sociale "
            "n'est pas associé à un compte usager."
        ) == form.errors["__all__"][0]


def test_suggest_barriers():
    assert suggest_barriers({}) == {}
    assert suggest_barriers(
        {
            "resourceless": True,
            "rsa_allocation": True,
            "ass_allocation": False,
            "rqth_employee": True,
            "isolated_parent": True,
            "ase_exit": True,
            "refugee": True,
            "low_level_in_french": True,
            "mobility_issue": True,
            "housing_issue": True,  # No barrier among the 7 matches it
        }
    ) == {
        ProSupportReportBarrier.HEALTH: ["Titulaire de la RQTH"],
        ProSupportReportBarrier.MOBILITY: ["Problème de mobilité"],
        ProSupportReportBarrier.FAMILY: ["Parent isolé", "Sortant de l'ASE (Aide Sociale à l'Enfance)"],
        ProSupportReportBarrier.FINANCIAL: ["Sans ressources", "Bénéficiaire du RSA"],
        ProSupportReportBarrier.LEGAL: ["Réfugié statutaire ou bénéficiaire de la protection subsidiaire"],
        ProSupportReportBarrier.LITERACY: ["Maîtrise de la langue française inférieure au niveau A1"],
    }
