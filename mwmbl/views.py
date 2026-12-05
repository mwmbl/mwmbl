from collections import defaultdict
from logging import getLogger
from typing import Optional
from urllib.parse import urlencode

import objgraph
import psutil
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.forms import CharField, ModelForm, RadioSelect
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from django.views.generic import DetailView, ListView

from mwmbl.crawler.app import stats_manager
from mwmbl.justext.core import (
    DEFAULT_ENC_ERRORS,
    DEFAULT_ENCODING,
    LENGTH_HIGH_DEFAULT,
    LENGTH_LOW_DEFAULT,
    MAX_HEADING_DISTANCE_DEFAULT,
    MAX_LINK_DENSITY_DEFAULT,
    NO_HEADINGS_DEFAULT,
    STOPWORDS_HIGH_DEFAULT,
    STOPWORDS_LOW_DEFAULT,
    ParagraphMaker,
    classify_paragraphs,
    html_to_dom,
    preprocessor,
    revise_paragraph_classification,
)
from mwmbl.models import Curation, DomainSubmission, FlagCuration
from mwmbl.search_setup import ranker
from mwmbl.tinysearchengine.indexer import Document, DocumentState
from mwmbl.tokenizer import tokenize
from mwmbl.utils import normalize_domain, parse_url, validate_domain

MAX_CURATED_SCORE = 1_111_111.0


logger = getLogger(__name__)


def justext_with_dom(
    html_text,
    stoplist,
    length_low=LENGTH_LOW_DEFAULT,
    length_high=LENGTH_HIGH_DEFAULT,
    stopwords_low=STOPWORDS_LOW_DEFAULT,
    stopwords_high=STOPWORDS_HIGH_DEFAULT,
    max_link_density=MAX_LINK_DENSITY_DEFAULT,
    max_heading_distance=MAX_HEADING_DISTANCE_DEFAULT,
    no_headings=NO_HEADINGS_DEFAULT,
    encoding=None,
    default_encoding=DEFAULT_ENCODING,
    enc_errors=DEFAULT_ENC_ERRORS,
):
    """
    Converts an HTML page into a list of classified paragraphs. Each paragraph
    is represented as instance of class ˙˙justext.paragraph.Paragraph˙˙.
    """
    dom = html_to_dom(html_text, default_encoding, encoding, enc_errors)

    titles = dom.xpath("//title")
    title = titles[0].text if len(titles) > 0 else None

    dom = preprocessor(dom)

    paragraphs = ParagraphMaker.make_paragraphs(dom)

    classify_paragraphs(
        paragraphs, stoplist, length_low, length_high, stopwords_low, stopwords_high, max_link_density, no_headings
    )
    revise_paragraph_classification(paragraphs, max_heading_distance)

    return paragraphs, title


def _prepare_results(results: Optional[list[Document]]) -> Optional[dict[str, list[Document]]]:
    if results is None:
        return None

    grouped_domain_results = defaultdict(list)
    for result in results:
        domain = parse_url(result.url).netloc
        grouped_domain_results[domain].append(result)

    return dict(grouped_domain_results)


def index(request):
    activity, query, results = _get_results_and_activity(request, use_external_search=True)
    return render(
        request,
        "index.html",
        {
            "results": _prepare_results(results),
            "query": query,
            "user": request.user,
            "activity": activity,
            "footer_links": settings.FOOTER_LINKS,
        },
    )


def home_fragment(request):
    # Two triggers reach this view. The one on every keystroke asks for index results only;
    # a second, longer-debounced one passes external=1 once the query has settled, and that
    # is the only one that may call Wikipedia. Without the split, typing a 15-character
    # query cost us a dozen Wikipedia calls to answer one question - see mwmbl.templates.
    use_external_search = request.GET.get("external") == "1"
    activity, query, results = _get_results_and_activity(request, use_external_search)
    response = render(
        request,
        "home.html",
        {
            "results": _prepare_results(results),
            "query": query,
            "activity": activity,
        },
    )

    # Encode the new query string
    if query:
        new_query_string = urlencode({"q": query}, doseq=True)
        new_url = "/?" + new_query_string
    else:
        new_url = "/"
    response["HX-Replace-Url"] = new_url
    return response


def _get_results_and_activity(request, use_external_search: bool):
    query = request.GET.get("q")
    if query:
        # There may be extra results in the request that we need to add in
        # format is ?enhanced=google&title=title1&url=url1&extract=extract1&title=title2&url=url2&extract=extract2
        # source = request.GET.get("enhanced", "unknown")
        titles = request.GET.getlist("title")
        urls = request.GET.getlist("url")
        extracts = request.GET.getlist("extract")

        term = " ".join(tokenize(query))

        # For now, we only support the Google source
        additional_results = [
            Document(
                title=title, url=url, extract=extract, score=100.0 * 2**-i, term=term, state=DocumentState.FROM_GOOGLE
            )
            for i, (title, url, extract) in enumerate(zip(titles, urls, extracts))
        ]

        results = ranker.search(query, additional_results=additional_results, use_external_search=use_external_search)
        activity = None
    else:
        results = None
        activity = (
            Curation.objects.filter(flag_curation_set__isnull=True)
            .order_by("-timestamp")[:8]
            .select_related("user")
            .prefetch_related("flag_curation_set")
        )
    return activity, query, results


CURATION_DEPRECATED = "Curation is deprecated and no longer changes the index. This endpoint will be removed."


def _curation_deprecated() -> HttpResponse:
    return HttpResponse(CURATION_DEPRECATED, status=410, content_type="text/plain")


@require_http_methods(["POST"])
def add_url(request):
    """Deprecated: answers 410 Gone and changes nothing."""
    return _curation_deprecated()


class DomainSubmissionForm(ModelForm):
    class Meta:
        model = DomainSubmission
        fields = ["name"]

    name = CharField(validators=[validate_domain])

    def clean_name(self):
        """
        Domain names or URLs are allowed. If a URL is submitted, just extract the domain.
        """
        return normalize_domain(self.cleaned_data["name"])


class DomainSubmissionApprovalForm(ModelForm):
    class Meta:
        model = DomainSubmission
        fields = ["status", "rejection_reason", "rejection_detail"]


@login_required
def submit_domain(request):
    if request.method == "POST":
        form = DomainSubmissionForm(request.POST)
        if form.is_valid():
            domain_submission = form.save(commit=False)
            domain_submission.submitted_by = request.user
            domain_submission.submitted_on = timezone.now()
            domain_submission.save()
            return redirect("domain_submissions")
    else:
        form = DomainSubmissionForm()
    return render(request, "mwmbl/domain_submission.html", {"form": form})


class DomainSubmissionListView(ListView):
    model = DomainSubmission
    template_name = "mwmbl/domain_submission_list.html"
    paginate_by = 20

    def get_queryset(self):
        return DomainSubmission.objects.all().order_by("-submitted_on").select_related("submitted_by")


@require_http_methods(["POST"])
def approve(request):
    """Deprecated: answers 410 Gone and changes nothing."""
    return _curation_deprecated()


@require_http_methods(["POST"])
def revert_current_curation(request):
    """Deprecated: answers 410 Gone and changes nothing."""
    return _curation_deprecated()


def _get_document_state(validated: bool, source: str) -> Optional[DocumentState]:
    if validated:
        if source.lower() == "user":
            return DocumentState.FROM_USER_APPROVED
        elif source.lower() == "google":
            return DocumentState.FROM_GOOGLE_APPROVED
        else:
            return DocumentState.ORGANIC_APPROVED
    elif source.lower() == "user":
        return DocumentState.FROM_USER
    elif source.lower() == "google":
        return DocumentState.FROM_GOOGLE
    else:
        return None


class CurationsView(ListView):
    paginate_by = 40
    model = Curation
    template_name = "mwmbl/curations.html"

    def get_queryset(self):
        return (
            Curation.objects.select_related("user").prefetch_related("flag_curation_set").all().order_by("-timestamp")
        )


class CurationDetailView(DetailView):
    model = Curation

    def get_context_data(self, **kwargs):
        flags = FlagCuration.objects.filter(curation=self.object, status="PENDING")
        return super().get_context_data(flags=flags, **kwargs)


class CurationFlagForm(ModelForm):
    class Meta:
        model = FlagCuration
        fields = ["flag", "reason"]
        widgets = {
            "flag": RadioSelect(),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["flag"].widget.attrs["class"] = "form-select"


@login_required
def flag_curation(request, curation_id):
    if request.method == "POST":
        form = CurationFlagForm(request.POST)
        if form.is_valid():
            curation = form.save(commit=False)
            curation.user = request.user
            curation.timestamp = timezone.now()
            curation.curation_id = curation_id
            curation.save()
            return render(request, "mwmbl/flag_curation_success.html")
    else:
        form = CurationFlagForm()
    return render(request, "mwmbl/flag_curation.html", {"form": form, "curation_id": curation_id})


@require_http_methods(["POST"])
def flag_curation_update(request, flag_curation_id):
    """Deprecated: answers 410 Gone and changes nothing."""
    return _curation_deprecated()


class CurationFlagListView(LoginRequiredMixin, ListView):
    model = FlagCuration
    template_name = "mwmbl/flag_curation_list.html"

    def get_queryset(self):
        return FlagCuration.objects.filter(status="PENDING").order_by("-timestamp")


def domain_view(request, domain):
    if request.method == "POST":
        if request.user.has_perm("mwmbl.change_domain_submission_status"):
            instance_id = request.POST.get("id")
            if instance_id is not None:
                instance = DomainSubmission.objects.get(id=instance_id)
                form = DomainSubmissionApprovalForm(request.POST, instance=instance)
                if form.is_valid():
                    form.save()

    domain_stats = stats_manager.get_stats_for_domain(domain)
    domain_submissions = DomainSubmission.objects.filter(name=domain).order_by("-submitted_on")

    # Add a form if the user is a moderator
    if request.user.has_perm("mwmbl.change_domain_submission_status"):
        pending_submissions = DomainSubmission.objects.filter(name=domain, status="PENDING").order_by("-submitted_on")
        forms = [DomainSubmissionApprovalForm(instance=submission) for submission in pending_submissions]
    else:
        forms = []

    context = {
        "domain_stats": domain_stats,
        "domain_submissions": domain_submissions,
        "forms": forms,
    }

    return render(request, "mwmbl/domain.html", context)


def memory_view(request):
    process = psutil.Process()
    memory_info = process.memory_info()
    most_common_objects = objgraph.most_common_types(limit=100)
    growth = objgraph.growth(limit=100)
    return render(
        request,
        "mwmbl/memory.html",
        {
            "most_common_objects": most_common_objects,
            "growth": growth,
            "memory_info": memory_info,
        },
    )
