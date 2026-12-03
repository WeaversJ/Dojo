from django.http import HttpResponse
from django.template.loader import render_to_string
from django.views.decorators.cache import cache_page
from django.views.decorators.http import require_GET

from . import seo


@require_GET
@cache_page(60 * 60)
def robots_txt(request):
    return HttpResponse(seo.robots_txt(), content_type='text/plain; charset=utf-8')


@require_GET
@cache_page(60 * 60)
def sitemap_xml(request):
    xml = render_to_string('network/sitemap.xml', {'urls': seo.sitemap_urls()})
    return HttpResponse(xml, content_type='application/xml; charset=utf-8')
