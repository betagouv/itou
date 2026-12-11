from django.conf import settings
from django.core.paginator import EmptyPage, Page, PageNotAnInteger, Paginator
from django.db import connection
from django.utils.functional import cached_property


class ItouPaginator(Paginator):
    def __init__(self, object_list, per_page, orphans=0, allow_empty_first_page=True, max_pages_num=10):
        super().__init__(object_list, per_page, orphans=orphans, allow_empty_first_page=allow_empty_first_page)
        self.max_pages_num = max_pages_num

    def validate_number(self, number):
        # Be lenient: deliver the first page if the number is not an integer,
        # and the last page if it is out of range (e.g. after the last item of the last page was removed).
        # This applies to every view using this paginator.
        try:
            return super().validate_number(number)
        except PageNotAnInteger:
            number = 1
        except EmptyPage:
            number = self.num_pages
        # Still raise when there is no page at all (empty list with allow_empty_first_page=False)
        return super().validate_number(number)

    def _get_page(self, *args, **kwargs):
        return ItouPage(*args, **kwargs)


class ItouPage(Page):
    def __init__(self, object_list, number, paginator):
        super().__init__(object_list, number, paginator)

        total_pages = paginator.num_pages
        if total_pages <= paginator.max_pages_num:
            pages_to_display = paginator.page_range
        else:
            first = number - (paginator.max_pages_num // 2)
            last = first + paginator.max_pages_num
            if first <= 0:
                first = 1
                last = first + paginator.max_pages_num
            elif last >= total_pages:
                last = total_pages
                first = last - paginator.max_pages_num
            pages_to_display = range(first, last + 1)

        self.pages_to_display = pages_to_display
        self.display_pager = total_pages > 1


def pager(queryset, page, items_per_page=settings.PAGE_SIZE_SMALL, pages_num=10):
    """
    A generic pager built on top of Django core's Paginator.
    https://docs.djangoproject.com/en/dev/topics/pagination/

    Arguments:
        queryset: QuerySet, a queryset object to paginate
        page: int, current page number
        items_per_page: int, number of items per page
        pages_num: int, number of pages to display

    Returns:
        custom_pager: a django.core.paginator.Page instance with a few additional attributes:
            pages_to_display: list, allow to iterate and create a google-style pager
            display_pager: bool, True if there are more than one page to display
    """
    return ItouPaginator(queryset, items_per_page, max_pages_num=pages_num).page(page)


class FuzzyCount(int):
    def __str__(self):
        return f"Environ {super().__str__()}"


class FuzzyCountPaginator(Paginator):
    """
    Paginator that uses PostgreSQL statistics for fast approximate counts.
    On large tables, COUNT(*) is slow. This paginator uses pg_class.reltuples (updated by ANALYZE)
    for unfiltered queries, falling back to precise counts when filters are applied or stats are unavailable.
    """

    @cached_property
    def count(self):
        if self.object_list.query.where:
            return super().count

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT reltuples FROM pg_class WHERE relname = %s;",
                [self.object_list.model._meta.db_table],
            )
            result = cursor.fetchone()
            # reltuples is -1 if the table has never been analyzed
            if result is None or result[0] < 1:
                return super().count
            return FuzzyCount(result[0])
