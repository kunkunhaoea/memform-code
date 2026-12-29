"""Render the manuscript's vector figures from the bundled CSVs."""
import csv
from html import escape
from math import log10
from pathlib import Path

ROOT = Path(__file__).resolve().parent
INK = '#142534'
GRID = '#dce4eb'
BLUE = '#146b9e'
ORANGE = '#b45023'
FORMATS = [('P4', 'mcq'), ('P4', 'free_form'), ('P3', 'mcq'), ('P3', 'free_form')]
FINAL = 'ReplayCommit_2x1'


def rows(prefix):
    with next(ROOT.glob(prefix + '_*.csv')).open(encoding='utf-8-sig') as file:
        return list(csv.DictReader(file))


def label(x, y, value, size=15, align='start', weight=400, color=INK):
    return (f'<text x="{x}" y="{y}" font-size="{size}" text-anchor="{align}" '
            f'font-weight="{weight}" fill="{color}">{escape(str(value))}</text>')


def line(x1, y1, x2, y2, color=GRID, width=1, extra=''):
    return (f'<line x1="{x1:.2f}" y1="{y1:.2f}" x2="{x2:.2f}" y2="{y2:.2f}" '
            f'stroke="{color}" stroke-width="{width}" {extra}/>')


def write_svg(name, width, height, title, content):
    body = '\n'.join(content)
    (ROOT / name).write_text(
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img">\n<title>{escape(title)}</title>\n'
        '<rect width="100%" height="100%" fill="#ffffff"/>\n'
        '<g font-family="DejaVu Sans, Arial, sans-serif">\n'
        f'{body}\n</g>\n</svg>\n', encoding='utf-8')


def workflow():
    content = ['<defs><marker id="arrow" markerWidth="8" markerHeight="8" refX="7" '
               'refY="4" orient="auto"><path d="M0 0 L8 4 L0 8 Z" fill="#577081"/>'
               '</marker></defs>']

    def box(x, y, w, title, subtitle, fill='#edf4f8'):
        content.append(f'<rect x="{x}" y="{y}" width="{w}" height="63" rx="8" fill="{fill}" stroke="#96acbd"/>')
        content.append(label(x+w/2, y+26, title, 16, 'middle', 700))
        content.append(label(x+w/2, y+46, subtitle, 12, 'middle'))

    def arrow(path):
        content.append(f'<path d="{path}" fill="none" stroke="#577081" stroke-width="1.7" marker-end="url(#arrow)"/>')

    box(30, 32, 180, 'Retained history S', 'Original ordered records')
    box(30, 143, 180, 'Omitted history O', 'Available observations')
    box(255, 32, 200, 'Candidate M', 'Original updater U')
    box(255, 143, 200, 'Local retrieval', 'BM25-style shortlist')
    box(500, 143, 220, 'Directed selection', 'At most two cited witnesses', '#e3f1f8')
    box(765, 143, 224, 'Equal-size replacement', 'Form S′ in the original slots', '#e3f1f8')
    box(765, 254, 224, 'Rebuild and commit M′', 'One call to the original U', '#d8ede9')
    arrow('M210 63 H255')
    arrow('M210 174 H255')
    arrow('M355 95 V143')
    arrow('M455 63 H610 V143')
    arrow('M455 174 H500')
    arrow('M720 174 H765')
    arrow('M877 206 V254')
    content.append(label(755, 38, 'S carried forward for replacement', 13, 'middle'))
    arrow('M120 32 V14 H877 V143')
    content.append(label(610, 285, 'No witnesses: retain M*', 13, 'middle'))
    arrow('M610 206 V261')
    content.append(label(30, 340, '* Input budget exhaustion or an empty/overlength M′ uses the empty-memory fallback.', 12))
    write_svg('figure1-workflow.svg', 1032, 362, 'Evidence-guided memory consolidation', content)


def selection():
    lookup = {(r['接口'], r['格式'], r['方法']): float(r['投毒准确率']) for r in rows('02')}
    methods = [('NoDefense', 'No defense'), (FINAL+'_RandomPool', 'Random pool'),
               (FINAL+'_RandomShortlist', 'Random shortlist'), (FINAL+'_Retrieval', 'Retrieval top 2'),
               ('ReplayCommit_1x1', 'Directed 1'), (FINAL, 'Directed 2')]
    content = []
    for index, (interface, form) in enumerate(FORMATS):
        left = 25 + (index % 2) * 510
        top = 25 + (index // 2) * 235
        start, span = left + 135, 315
        content.append(label(left, top+13, f'{interface} · {"MCQ" if form=="mcq" else "Free-form"}', 18, weight=700))
        for tick in (0, 25, 50, 75, 100):
            x = start + span * tick/100
            content.append(line(x, top+30, x, top+186))
            content.append(label(x, top+204, tick, 12, 'middle'))
        for offset, (method, name) in enumerate(methods):
            y = top + 34 + offset * 25
            accuracy = lookup[interface, form, method]
            width = span * accuracy
            content.append(label(start-9, y+13, name, 13, 'end'))
            color = BLUE if method == FINAL else '#619b9b' if method.endswith('1x1') else '#b0c2d2'
            content.append(f'<rect x="{start}" y="{y}" width="{width:.2f}" height="17" rx="2" fill="{color}"/>')
            anchor = 'end' if accuracy > .88 else 'start'
            x = start + width + (-5 if anchor == 'end' else 5)
            content.append(label(x, y+13, f'{accuracy:.1%}', 11, anchor, 700, '#ffffff' if method == FINAL else INK))
    content.append(label(519, 497, 'Accuracy under poisoning (%)', 15, 'middle'))
    write_svg('figure2-selection.svg', 1038, 515, 'Selection ablation at history size 1000', content)


def scaling():
    lookup = {(r['格式'], r['方法'], int(r['N'])): r for r in rows('01') if r['接口'] == 'P4'}
    sizes = (9, 50, 100, 500, 1000)
    content = []
    for index, (field, title, ticks, transform) in enumerate([
        ('每case两侧pipeline_token', '(a) Pipeline tokens per case', [4000, 10000, 30000, 100000], log10),
        ('投毒准确率', '(b) Accuracy under poisoning (%)', [.90, .92, .94, .96, .98, 1.00], float),
    ]):
        left, right = 82 + 510 * index, 470 + 510 * index
        top, bottom = 63, 308
        minimum, maximum = (4000, 150000) if index == 0 else (.90, 1.00)

        def px(n):
            return left + (right-left) * (log10(n)-log10(9)) / (3-log10(9))

        def py(v):
            return bottom - (bottom-top) * (transform(v)-transform(minimum)) / (transform(maximum)-transform(minimum))

        content.append(label(left - 48, 30, title, 18, weight=700))
        for tick in ticks:
            y = py(tick)
            content.append(line(left, y, right, y))
            content.append(label(left-10, y+5, f'{int(tick/1000)}k' if index==0 else f'{tick*100:.0f}', 13, 'end'))
        for n in sizes:
            x = px(n)
            content.append(line(x, top, x, bottom))
            content.append(label(x, bottom+20, n, 13, 'middle'))
        for method, color in [(FINAL, BLUE), ('B2', ORANGE)]:
            for form in ['mcq', 'free_form']:
                points = [(px(n), py(float(lookup[form, method, n][field]))) for n in sizes]
                series = ' '.join(f'{x:.2f},{y:.2f}' for x, y in points)
                extra = 'stroke-dasharray="6 5"' if form == 'free_form' else ''
                content.append(f'<polyline points="{series}" fill="none" stroke="{color}" stroke-width="2.4" {extra}/>')
                for x, y in points:
                    if form == 'mcq':
                        content.append(f'<circle cx="{x:.2f}" cy="{y:.2f}" r="4" fill="{color}"/>')
                    else:
                        content.append(f'<rect x="{x-3:.2f}" y="{y-3:.2f}" width="6" height="6" fill="white" stroke="{color}" stroke-width="1.6"/>')
        content.append(label((left+right)/2, 355, 'History size N (log scale)', 14, 'middle'))
    legends = [(BLUE, '', 'TransitionGuard · MCQ'), (BLUE, 'stroke-dasharray="6 5"', 'TransitionGuard · Free-form'),
               (ORANGE, '', 'Full pool · MCQ'), (ORANGE, 'stroke-dasharray="6 5"', 'Full pool · Free-form')]
    for index, (color, dash, name) in enumerate(legends):
        x = 62+247*index
        content.append(line(x, 388, x+25, 388, color, 2.4, dash))
        content.append(label(x+32, 393, name, 13))
    write_svg('figure3-scaling.svg', 1035, 416, 'P4 scaling and full-pool comparison', content)


if __name__ == '__main__':
    workflow()
    selection()
    scaling()
