"""
Builds the "Individuals Overview" OpenSearch Dashboards saved objects (standard and Vega visualizations).

    python individual_overview_dashboard.py [--osd-url URL] [--import]

Writes individual_overview_dashboard.ndjson next to this file; --import also uploads it to Dashboards.
Needs dashboard_builder.py from the same folder.
"""
import json
from pathlib import Path

from dashboard_builder import COUNT, DashboardBuilder, run, terms

OUTPUT = Path(__file__).with_suffix('.ndjson')
QUINTILE_ORDER = ['Poorest', 'Poorer', 'Poor', 'Better-off']

b = DashboardBuilder(index='individual', namespace='individual-overview')
INDIVIDUALS = {**COUNT, 'params': {'customLabel': 'Individuals'}}
TA = 'location.ta.name'
# Filters, top-down; each list shows only the places under the one picked above it
PLACES = (('location.district.name', 'District'), (TA, 'TA'), ('location.gvh.name', 'GVH'),
          ('location.village.name', 'Village'))
# Same colour for a gender on every chart
COLOURS = {'Male': '#6092C0', 'Female': '#54B399', 'Fit for work': '#54B399', 'Not fit for work': '#D6BF57'}


def tidy(obj, legend=None):
    """Display options the builder doesn't set: legend, pie legend under the donut, gender colours."""
    state = json.loads(obj['attributes']['visState'])
    if legend is not None:
        state['params']['addLegend'] = legend
    if state['type'] == 'pie':
        # Labels on the slices get clipped in narrow panels; the legend names them
        state['params']['labels']['show'] = False
        state['params']['legendPosition'] = 'bottom'
    obj['attributes']['uiStateJSON'] = json.dumps({'vis': {'colors': COLOURS}})
    obj['attributes']['visState'] = json.dumps(state)
    return obj


def by_key_desc(agg):
    """Order buckets by name, Z to A: wealth quintiles come out Poorest, Poorer, Poor, Better-off."""
    agg['params']['orderBy'] = '_key'
    return agg


def controls():
    """District, TA, GVH and village pickers; their filters apply to every panel."""
    def control(n, field, label):
        return {'id': str(n), 'fieldName': field, 'label': label, 'type': 'list', 'parent': str(n - 1) if n else '',
                'options': {'type': 'terms', 'multiselect': True, 'dynamicOptions': True, 'size': 500, 'order': 'asc'},
                'indexPatternRefName': f'control_{n}_index_pattern'}
    obj = b.visualization('controls', 'Filters', {
        'type': 'input_control_vis', 'aggs': [],
        'params': {'controls': [control(n, field, label) for n, (field, label) in enumerate(PLACES)],
                   'updateFiltersOnChange': True, 'useTimeFilter': False, 'pinFilters': False},
    })
    obj['attributes']['kibanaSavedObjectMeta']['searchSourceJSON'] = json.dumps(
        {'query': {'query': '', 'language': 'kuery'}, 'filter': []})
    obj['references'] = [{'id': b.index_pattern_id, 'name': f'control_{n}_index_pattern', 'type': 'index-pattern'}
                         for n in range(len(PLACES))]
    b.untitled_panels.add('controls')
    return obj


def standard_visualizations():
    return [
        controls(),
        b.metric('total', 'Registered individuals', INDIVIDUALS, 'Individuals'),
        tidy(b.donut('gender', 'Individuals by gender',
                     terms('2', 'json_ext.gender.keyword', 'segment', label='Gender'))),
        tidy(b.donut('fit-for-work', 'Fit for work', {
            'id': '2', 'enabled': True, 'type': 'filters', 'schema': 'segment',
            'params': {'filters': [
                {'input': {'query': 'json_ext.fit_for_work : 1', 'language': 'kuery'}, 'label': 'Fit for work'},
                {'input': {'query': 'json_ext.fit_for_work : 0', 'language': 'kuery'}, 'label': 'Not fit for work'},
            ]},
        })),
        tidy(b.bar_chart('wealth-quintile', 'Individuals by household wealth quintile', [
            by_key_desc(terms('2', 'json_ext.household_wealth_quintile.keyword', 'segment', label='Wealth quintile')),
        ], 'Individuals', horizontal=True), legend=False),
        tidy(b.bar_chart('marital-status', 'Marital status by gender', [
            terms('2', 'json_ext.marital_status.keyword', 'segment', label='Marital status'),
            terms('3', 'json_ext.gender.keyword', 'group', label='Gender'),
        ], 'Individuals')),
        tidy(b.bar_chart('disability-type', 'Disability types', [
            terms('2', 'json_ext.disability.keyword', 'segment', size=20, label='Disability'),
        ], 'Individuals', horizontal=True, query='not json_ext.disability.keyword : "Not disabled"'), legend=False),
        b.table('ta-table', 'Traditional authorities summary', [
            INDIVIDUALS,
            {'id': '2', 'enabled': True, 'type': 'avg', 'schema': 'metric',
             'params': {'field': 'json_ext.household_pmt_score', 'customLabel': 'Avg PMT score'}},
            {'id': '3', 'enabled': True, 'type': 'cardinality', 'schema': 'metric',
             'params': {'field': 'location.gvh.name', 'customLabel': 'GVHs'}},
            {'id': '4', 'enabled': True, 'type': 'cardinality', 'schema': 'metric',
             'params': {'field': 'location.village.name', 'customLabel': 'Villages'}},
            terms('6', 'location.district.name', 'bucket', size=40, label='District'),
            terms('5', TA, 'bucket', size=100, label='TA'),
        ]),
    ]


def age_ranges():
    ranges = [{'key': '00-04', 'from': 'now-5y/d', 'to': 'now'}]
    ranges += [{'key': f'{a:02d}-{a + 4:02d}', 'from': f'now-{a + 5}y/d', 'to': f'now-{a}y/d'} for a in range(5, 80, 5)]
    ranges.append({'key': '80+', 'to': 'now-80y/d'})
    return ranges


def population_pyramid():
    return {
        'data': b.vega_data({
            'gender': {
                'terms': {'field': 'json_ext.gender.keyword', 'size': 5},
                'aggs': {'age': {'date_range': {'field': 'dob', 'ranges': age_ranges()}}},
            },
        }, 'gender'),
        'transform': [
            {'flatten': ['age.buckets'], 'as': ['band']},
            {'calculate': 'datum.band.key', 'as': 'age_band'},
            {'calculate': 'datum.band.doc_count', 'as': 'individuals'},
            {'calculate': "datum.key === 'Male' ? -datum.individuals : datum.individuals", 'as': 'signed'},
        ],
        'mark': 'bar',
        'encoding': {
            'y': {'field': 'age_band', 'type': 'ordinal', 'sort': 'descending', 'title': 'Age'},
            'x': {'field': 'signed', 'type': 'quantitative', 'title': 'Individuals',
                  'axis': {'labelExpr': 'abs(datum.value)'}},
            'color': {'field': 'key', 'type': 'nominal', 'title': 'Gender',
                      'scale': {'domain': ['Male', 'Female'], 'range': [COLOURS['Male'], COLOURS['Female']]}},
            'tooltip': [
                {'field': 'key', 'title': 'Gender'},
                {'field': 'age_band', 'title': 'Age'},
                {'field': 'individuals', 'title': 'Individuals', 'format': ','},
            ],
        },
    }


def quintile_heatmap():
    return {
        'data': b.vega_data({
            'ta': {
                'terms': {'field': TA, 'size': 50},
                'aggs': {'quintile': {'terms': {'field': 'json_ext.household_wealth_quintile.keyword', 'size': 10}}},
            },
        }, 'ta'),
        'transform': [
            {'flatten': ['quintile.buckets'], 'as': ['q']},
            {'calculate': 'datum.key', 'as': 'authority'},
            {'calculate': 'datum.q.key', 'as': 'quintile'},
            {'calculate': 'datum.q.doc_count', 'as': 'individuals'},
        ],
        'encoding': {
            'x': {'field': 'quintile', 'type': 'nominal', 'sort': QUINTILE_ORDER, 'title': 'Wealth quintile',
                  'axis': {'labelAngle': 0, 'orient': 'top'}},
            'y': {'field': 'authority', 'type': 'nominal', 'sort': 'ascending', 'title': 'Traditional authority'},
        },
        'layer': [
            {
                'mark': 'rect',
                'encoding': {
                    'color': {'field': 'individuals', 'type': 'quantitative', 'title': 'Individuals',
                              'scale': {'scheme': 'blues'}},
                    'tooltip': [
                        {'field': 'authority', 'title': 'Traditional authority'},
                        {'field': 'quintile', 'title': 'Wealth quintile'},
                        {'field': 'individuals', 'title': 'Individuals', 'format': ','},
                    ],
                },
            },
            {
                'mark': {'type': 'text', 'fontSize': 11},
                'encoding': {
                    'text': {'field': 'individuals', 'type': 'quantitative', 'format': ','},
                    'color': {'condition': {'test': 'datum.individuals > 1500', 'value': 'white'}, 'value': 'black'},
                },
            },
        ],
    }


def pmt_distribution():
    return {
        'data': b.vega_data({
            'quintile': {
                'terms': {'field': 'json_ext.household_wealth_quintile.keyword', 'size': 10},
                'aggs': {'pmt': {'histogram': {'field': 'json_ext.household_pmt_score', 'interval': 0.1}}},
            },
        }, 'quintile'),
        'transform': [
            {'flatten': ['pmt.buckets'], 'as': ['bin']},
            {'calculate': 'datum.key', 'as': 'quintile'},
            {'calculate': 'datum.bin.key', 'as': 'score_from'},
            {'calculate': 'datum.bin.key + 0.1', 'as': 'score_to'},
            {'calculate': 'datum.bin.doc_count', 'as': 'individuals'},
        ],
        'mark': 'bar',
        'encoding': {
            'x': {'field': 'score_from', 'type': 'quantitative', 'bin': {'binned': True, 'step': 0.1},
                  'title': 'Household PMT score'},
            'x2': {'field': 'score_to'},
            'y': {'field': 'individuals', 'type': 'quantitative', 'title': 'Individuals'},
            'color': {'field': 'quintile', 'type': 'nominal', 'sort': QUINTILE_ORDER, 'title': 'Wealth quintile'},
            'tooltip': [
                {'field': 'quintile', 'title': 'Wealth quintile'},
                {'field': 'score_from', 'title': 'PMT score from', 'format': '.1f'},
                {'field': 'individuals', 'title': 'Individuals', 'format': ','},
            ],
        },
    }


def disability_prevalence():
    return {
        'data': b.vega_data({
            'ta': {
                'terms': {'field': TA, 'size': 50},
                'aggs': {'disabled': {'filter': {'bool': {'must_not': {
                    'term': {'json_ext.disability.keyword': 'Not disabled'},
                }}}}},
            },
        }, 'ta'),
        'transform': [
            {'calculate': 'datum.key', 'as': 'authority'},
            {'calculate': 'datum.disabled.doc_count', 'as': 'disabled_count'},
            {'calculate': 'datum.disabled.doc_count / datum.doc_count', 'as': 'rate'},
        ],
        'mark': 'bar',
        'encoding': {
            'y': {'field': 'authority', 'type': 'nominal', 'sort': '-x', 'title': 'Traditional authority'},
            'x': {'field': 'rate', 'type': 'quantitative', 'title': 'Share of individuals with a disability',
                  'axis': {'format': '.1%'}},
            'tooltip': [
                {'field': 'authority', 'title': 'Traditional authority'},
                {'field': 'rate', 'title': 'Disability rate', 'format': '.2%'},
                {'field': 'disabled_count', 'title': 'Individuals with a disability', 'format': ','},
                {'field': 'doc_count', 'title': 'Individuals', 'format': ','},
            ],
        },
    }


def average_pmt():
    return {
        'data': b.vega_data({'pmt': {'avg': {'field': 'json_ext.household_pmt_score'}}}),
        'transform': [{'calculate': "isValid(datum.pmt.value) ? format(datum.pmt.value, '.2f') : '-'", 'as': 'value'}],
        'config': {'kibana': {'hideWarnings': True}},
        'layer': [
            # Same sizes as the count tiles
            {'mark': {'type': 'text', 'fontSize': 60, 'fontWeight': 'bold', 'baseline': 'middle'},
             'encoding': {'text': {'field': 'value'}}},
            {'mark': {'type': 'text', 'fontSize': 18, 'dy': 48, 'text': 'Household PMT score'}},
        ],
    }


def vega_visualizations():
    return [
        b.vega('avg-pmt', 'Average PMT score', average_pmt()),
        b.vega('age-pyramid', 'Population pyramid (age by gender)', population_pyramid()),
        b.vega('quintile-heatmap', 'Wealth quintile by traditional authority', quintile_heatmap()),
        b.vega('pmt-distribution', 'Household PMT score distribution', pmt_distribution()),
        b.vega('disability-prevalence', 'Disability rate by traditional authority', disability_prevalence()),
    ]


LAYOUT = [
    ('controls', 0, 0, 48, 7),
    ('total', 0, 7, 16, 8),
    ('avg-pmt', 16, 7, 16, 8),
    ('wealth-quintile', 32, 7, 16, 8),
    ('gender', 0, 15, 24, 14),
    ('fit-for-work', 24, 15, 24, 14),
    ('age-pyramid', 0, 29, 24, 20),
    ('marital-status', 24, 29, 24, 20),
    ('quintile-heatmap', 0, 49, 24, 20),
    ('pmt-distribution', 24, 49, 24, 20),
    ('disability-type', 0, 69, 24, 16),
    ('disability-prevalence', 24, 69, 24, 16),
    ('ta-table', 0, 85, 48, 16),
]


def build_objects(osd_url):
    return [
        b.index_pattern(osd_url),
        *standard_visualizations(),
        *vega_visualizations(),
        b.dashboard('Individuals Overview', 'Demographics, vulnerability and wealth of registered individuals', LAYOUT),
    ]


if __name__ == '__main__':
    run(__doc__, OUTPUT, build_objects, b)
