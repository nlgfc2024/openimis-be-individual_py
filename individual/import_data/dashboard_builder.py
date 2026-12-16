"""
Shared helpers for building OpenSearch Dashboards saved objects (standard and Vega visualizations) in code.
Used by the *_dashboard.py scripts in this folder.
"""
import argparse
import json
import urllib.request
import uuid

VEGA_LITE_SCHEMA = 'https://vega.github.io/schema/vega-lite/v5.json'
COUNT = {'id': '1', 'enabled': True, 'type': 'count', 'params': {}, 'schema': 'metric'}


def osd_request(osd_url, path, data=None, headers=None):
    request = urllib.request.Request(
        f'{osd_url}{path}', data=data, headers={'osd-xsrf': 'true', **(headers or {})}
    )
    with urllib.request.urlopen(request) as response:
        return json.load(response)


def search_source(query='', with_index=True):
    source = {'query': {'query': query, 'language': 'kuery'}, 'filter': []}
    if with_index:
        source['indexRefName'] = 'kibanaSavedObjectMeta.searchSourceJSON.index'
    return json.dumps(source)


def terms(agg_id, field, schema, size=10, label=None):
    params = {
        'field': field, 'orderBy': '1', 'order': 'desc', 'size': size,
        'otherBucket': False, 'otherBucketLabel': 'Other', 'missingBucket': False, 'missingBucketLabel': 'Missing',
    }
    if label:
        params['customLabel'] = label
    return {'id': agg_id, 'enabled': True, 'type': 'terms', 'schema': schema, 'params': params}


def unique_count(agg_id, field, label=None, schema='metric'):
    # precision_threshold 40000 keeps the count exact up to 40,000 distinct values
    params = {'field': field, 'json': json.dumps({'precision_threshold': 40000})}
    if label:
        params['customLabel'] = label
    return {'id': agg_id, 'enabled': True, 'type': 'cardinality', 'schema': schema, 'params': params}


def filters(agg_id, schema, queries):
    return {
        'id': agg_id, 'enabled': True, 'type': 'filters', 'schema': schema,
        'params': {'filters': [{'input': {'query': query, 'language': 'kuery'}, 'label': label}
                               for label, query in queries]},
    }


class DashboardBuilder:
    def __init__(self, index, namespace):
        self.index = index
        self.namespace = namespace
        self.index_pattern_id = self.object_id('index-pattern')
        self.untitled_panels = set()

    def object_id(self, slug):
        # 'other-namespace/slug' refers to a visualization from another dashboard script
        name = slug if '/' in slug else f'{self.namespace}/{slug}'
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f'openimis/{name}'))

    def index_pattern(self, osd_url):
        # fields are embedded so the visualizations work without a field refresh after import
        fields = osd_request(
            osd_url,
            f'/api/index_patterns/_fields_for_wildcard?pattern={self.index}'
            '&meta_fields=_source&meta_fields=_id&meta_fields=_type&meta_fields=_index&meta_fields=_score',
        )['fields']
        return {
            'id': self.index_pattern_id,
            'type': 'index-pattern',
            'attributes': {'title': self.index, 'fields': json.dumps(fields)},
            'references': [],
            'migrationVersion': {'index-pattern': '7.6.0'},
        }

    def visualization(self, slug, title, vis_state, query=''):
        return {
            'id': self.object_id(slug),
            'type': 'visualization',
            'attributes': {
                'title': title,
                'description': '',
                'version': 1,
                'uiStateJSON': '{}',
                'visState': json.dumps({'title': title, **vis_state}),
                'kibanaSavedObjectMeta': {'searchSourceJSON': search_source(query)},
            },
            'references': [{
                'id': self.index_pattern_id,
                'name': 'kibanaSavedObjectMeta.searchSourceJSON.index',
                'type': 'index-pattern',
            }],
            'migrationVersion': {'visualization': '7.10.0'},
        }

    def _without_index(self, obj):
        obj['attributes']['kibanaSavedObjectMeta']['searchSourceJSON'] = search_source(with_index=False)
        obj['references'] = []
        return obj

    def vega(self, slug, title, spec):
        # Vega specs carry their own index in the query
        return self._without_index(self.visualization(slug, title, {
            'type': 'vega',
            'aggs': [],
            'params': {'spec': json.dumps({'$schema': VEGA_LITE_SCHEMA, **spec}, indent=2)},
        }))

    def markdown(self, slug, title, text, show_title=False):
        if not show_title:
            self.untitled_panels.add(slug)
        return self._without_index(self.visualization(slug, title, {
            'type': 'markdown',
            'aggs': [],
            'params': {'fontSize': 12, 'openLinksInNewTab': False, 'markdown': text},
        }))

    def vega_data(self, aggs, buckets_path=None):
        # %context% applies the dashboard query bar and filters to the Vega query
        prop = f'aggregations.{buckets_path}.buckets' if buckets_path else 'aggregations'
        return {
            'url': {'%context%': True, 'index': self.index, 'body': {'size': 0, 'aggs': aggs}},
            'format': {'property': prop},
        }

    def metric(self, slug, title, agg, label):
        return self.visualization(slug, title, {
            'type': 'metric',
            'aggs': [agg],
            'params': {
                'addTooltip': True, 'addLegend': False, 'type': 'metric',
                'metric': {
                    'percentageMode': False, 'useRanges': False, 'colorSchema': 'Green to Red',
                    'metricColorMode': 'None', 'colorsRange': [{'from': 0, 'to': 10000}],
                    'labels': {'show': True}, 'invertColors': False,
                    'style': {'bgFill': '#000', 'bgColor': False, 'labelColor': False, 'subText': label,
                              'fontSize': 48},
                },
            },
        })

    def donut(self, slug, title, bucket_agg, metric_agg=COUNT):
        return self.visualization(slug, title, {
            'type': 'pie',
            'aggs': [metric_agg, bucket_agg],
            'params': {
                'type': 'pie', 'addTooltip': True, 'addLegend': True, 'legendPosition': 'right', 'isDonut': True,
                'labels': {'show': True, 'values': True, 'last_level': True, 'truncate': 100},
            },
        })

    def bar_chart(self, slug, title, bucket_aggs, value_label, horizontal=False, query='', metric_agg=COUNT):
        category_position, value_position = ('left', 'bottom') if horizontal else ('bottom', 'left')
        return self.visualization(slug, title, {
            'type': 'horizontal_bar' if horizontal else 'histogram',
            'aggs': [metric_agg, *bucket_aggs],
            'params': {
                'type': 'horizontal_bar' if horizontal else 'histogram',
                'grid': {'categoryLines': False},
                'categoryAxes': [{
                    'id': 'CategoryAxis-1', 'type': 'category', 'position': category_position, 'show': True,
                    'style': {}, 'scale': {'type': 'linear'},
                    'labels': {'show': True, 'filter': not horizontal, 'truncate': 200}, 'title': {},
                }],
                'valueAxes': [{
                    'id': 'ValueAxis-1', 'name': f'{value_position.capitalize()}Axis-1', 'type': 'value',
                    'position': value_position, 'show': True, 'style': {},
                    'scale': {'type': 'linear', 'mode': 'normal'},
                    'labels': {'show': True, 'rotate': 0, 'filter': False, 'truncate': 100},
                    'title': {'text': value_label},
                }],
                'seriesParams': [{
                    'show': True, 'type': 'histogram', 'mode': 'stacked',
                    'data': {'label': value_label, 'id': '1'}, 'valueAxis': 'ValueAxis-1',
                    'drawLinesBetweenPoints': True, 'lineWidth': 2, 'showCircles': True,
                }],
                'addTooltip': True, 'addLegend': True, 'legendPosition': 'right',
                'times': [], 'addTimeMarker': False, 'labels': {'show': False},
                'thresholdLine': {'show': False, 'value': 10, 'width': 1, 'style': 'full', 'color': '#E7664C'},
            },
        }, query)

    def table(self, slug, title, aggs, per_page=15):
        return self.visualization(slug, title, {
            'type': 'table',
            'aggs': aggs,
            'params': {
                'perPage': per_page, 'showPartialRows': False, 'showMetricsAtAllLevels': False,
                'showTotal': False, 'totalFunc': 'sum', 'percentageCol': '',
            },
        })

    def dashboard(self, title, description, layout):
        """layout: (visualization slug, x, y, w, h[, panel title]) on the 48-column dashboard grid"""
        panels, references = [], []
        for n, (slug, x, y, w, h, *panel_title) in enumerate(layout):
            panel_index = str(n + 1)
            config = {'hidePanelTitles': True} if slug in self.untitled_panels else {}
            if panel_title:
                config['title'] = panel_title[0]
            panels.append({
                'version': '2.9.0',
                'gridData': {'x': x, 'y': y, 'w': w, 'h': h, 'i': panel_index},
                'panelIndex': panel_index,
                'embeddableConfig': config,
                'panelRefName': f'panel_{n}',
            })
            references.append({'id': self.object_id(slug), 'name': f'panel_{n}', 'type': 'visualization'})
        return {
            'id': self.object_id('dashboard'),
            'type': 'dashboard',
            'attributes': {
                'title': title,
                'description': description,
                'hits': 0,
                'version': 1,
                'timeRestore': False,
                'optionsJSON': json.dumps({'hidePanelTitles': False, 'useMargins': True}),
                'panelsJSON': json.dumps(panels),
                'kibanaSavedObjectMeta': {'searchSourceJSON': search_source(with_index=False)},
            },
            'references': references,
            'migrationVersion': {'dashboard': '7.9.3'},
        }


def import_ndjson(osd_url, path):
    boundary = uuid.uuid4().hex
    body = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
        f'Content-Type: application/ndjson\r\n\r\n'
    ).encode() + path.read_bytes() + f'\r\n--{boundary}--\r\n'.encode()
    return osd_request(
        osd_url, '/api/saved_objects/_import?overwrite=true', data=body,
        headers={'Content-Type': f'multipart/form-data; boundary={boundary}'},
    )


def run(description, output, build_objects, builder):
    """Command line entry point: build_objects(osd_url) returns the saved objects to write."""
    parser = argparse.ArgumentParser(description=description, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--osd-url', default='http://localhost:5601/opensearch',
                        help='OpenSearch Dashboards base URL, used to read the index fields')
    parser.add_argument('--import', dest='do_import', action='store_true', help='upload the result to Dashboards')
    args = parser.parse_args()

    objects = build_objects(args.osd_url)
    output.write_text(''.join(json.dumps(obj) + '\n' for obj in objects))
    print(f'wrote {len(objects)} objects to {output}')
    print(f'dashboard id: {builder.object_id("dashboard")}')

    if args.do_import:
        result = import_ndjson(args.osd_url, output)
        print(f"imported: success={result.get('success')} count={result.get('successCount')}")
        for error in result.get('errors', []):
            print(f"  error: {error.get('type')} {error.get('title')} {error.get('error')}")
