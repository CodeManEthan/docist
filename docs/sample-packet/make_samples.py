"""Write the sample files the landing-page hero media is captured from.

Everything here is invented: the club, the street, the names (all
obvious placeholders) and the figures. Run from the repository root:

    .venv/bin/python docs/sample-packet/make_samples.py

It rewrites the four files next to this script:

    meeting-agenda.docx   one page
    budget.xlsx           two pages once converted
    sign-in-sheet.pdf     one page
    flyer-scan.jpg        a phone-photo-looking scan of a flyer

python-docx, openpyxl, reportlab and Pillow are the only imports; all but
python-docx are already app dependencies (pip install python-docx).
"""
import os
import random

from docx import Document
from docx.shared import Pt
from openpyxl import Workbook
from openpyxl.styles import Font
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from reportlab.lib.styles import getSampleStyleSheet

HERE = os.path.dirname(os.path.abspath(__file__))
ORG = 'Sample Street Community Club'
DATE = 'Thursday 14 January'


def agenda(path):
    doc = Document()
    style = doc.styles['Normal']
    style.font.name = 'Calibri'
    style.font.size = Pt(11)
    doc.add_heading(ORG, level=0)
    doc.add_paragraph(f'Monthly meeting agenda · {DATE} · 7:00 pm · Example Hall, Room B')
    doc.add_heading('Agenda', level=1)
    items = [
        ('7:00', 'Welcome and sign-in', 'Chair: Alex Example'),
        ('7:05', 'Minutes of the last meeting', 'Secretary: Sam Placeholder'),
        ('7:15', 'Budget for the coming year (see the budget sheet)', 'Treasurer: Pat Sample'),
        ('7:35', 'Spring clean-up day: volunteers and supplies', 'Jo Testperson'),
        ('7:50', 'Community garden: new raised beds', 'Lee Demo'),
        ('8:05', 'Notices and the flyer for the spring fair', 'Alex Example'),
        ('8:15', 'Any other business', ''),
        ('8:25', 'Date of the next meeting', ''),
    ]
    table = doc.add_table(rows=1, cols=3)
    table.style = 'Light List Accent 1'
    head = table.rows[0].cells
    head[0].text, head[1].text, head[2].text = 'Time', 'Item', 'Led by'
    for time, item, who in items:
        row = table.add_row().cells
        row[0].text, row[1].text, row[2].text = time, item, who
    doc.add_paragraph('Before the meeting: read the budget sheet and bring ideas for the spring fair.')
    doc.add_paragraph('All names in this packet are placeholders.').runs[0].italic = True
    doc.save(path)


def budget(path):
    wb = Workbook()
    ws = wb.active
    ws.title = 'Budget'
    ws.append(['Line', 'Category', 'Item', 'Last year', 'This year', 'Notes'])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    rng = random.Random(14)
    categories = {
        'Income': ['Membership dues', 'Spring fair stalls', 'Bake sale', 'Raffle',
                   'Hall hire', 'Garden plot fees', 'Donations', 'Grant: example fund'],
        'Events': ['Spring fair tents', 'Fair signage', 'Summer picnic', 'Autumn quiz',
                   'Winter social', 'Prizes', 'Refreshments', 'First aid kit'],
        'Garden': ['Raised bed timber', 'Soil and compost', 'Seeds and seedlings',
                   'Tools', 'Water butt', 'Fence repair', 'Mulch', 'Signage'],
        'Clean-up': ['Litter pickers', 'Gloves', 'Bin bags', 'Skip hire',
                     'Hi-vis vests', 'Paint', 'Brushes', 'Weed killer (non-toxic)'],
        'Running costs': ['Hall rent', 'Insurance', 'Printing', 'Postage',
                          'Website', 'Bank charges', 'Stationery', 'Newsletter'],
        'Reserve': ['Emergency fund', 'Equipment replacement', 'Next year float',
                    'Contingency', 'Repairs', 'Training', 'Accessibility', 'Misc'],
    }
    line = 1
    totals = [0, 0]
    for category, items in categories.items():
        for item in items:
            last = rng.randrange(40, 900)
            this = last + rng.randrange(-60, 120)
            note = rng.choice(['', '', 'Quote pending', 'Same as last year',
                               'Shared with garden', 'Estimate'])
            ws.append([line, category, item, last, this, note])
            totals[0] += last
            totals[1] += this
            line += 1
    # Plain numbers, not formulas: the converter reads cached values only.
    ws.append(['', '', 'Total', totals[0], totals[1], ''])
    wb.save(path)


def sign_in(path):
    styles = getSampleStyleSheet()
    doc = SimpleDocTemplate(path, pagesize=letter, leftMargin=0.8 * inch,
                            rightMargin=0.8 * inch, topMargin=0.8 * inch)
    rows = [['#', 'Name', 'Street', 'Signature']]
    examples = ['Alex Example', 'Sam Placeholder', 'Pat Sample']
    for n in range(1, 17):
        name = examples[n - 1] if n <= len(examples) else ''
        street = 'Sample Street' if name else ''
        rows.append([str(n), name, street, ''])
    table = Table(rows, colWidths=[0.4 * inch, 2.4 * inch, 1.8 * inch, 2.3 * inch],
                  rowHeights=0.36 * inch)
    table.setStyle(TableStyle([
        ('FONT', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#e8eef7')),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#9aa4b2')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('FONTNAME', (1, 1), (1, 3), 'Helvetica-Oblique'),
    ]))
    doc.build([
        Paragraph(f'{ORG}: sign-in sheet', styles['Title']),
        Paragraph(f'Monthly meeting, {DATE}', styles['Normal']),
        Spacer(1, 0.25 * inch),
        table,
    ])


def _font(size, bold=False):
    name = 'DejaVuSans-Bold.ttf' if bold else 'DejaVuSans.ttf'
    for folder in ('/usr/share/fonts/truetype/dejavu', '/usr/share/fonts/dejavu',
                   '/Library/Fonts'):
        candidate = os.path.join(folder, name)
        if os.path.exists(candidate):
            return ImageFont.truetype(candidate, size)
    return ImageFont.load_default(size)


def flyer(path):
    # The flyer itself, on letter-shaped paper.
    w, h = 1275, 1650
    paper = Image.new('RGB', (w, h), (252, 250, 244))
    d = ImageDraw.Draw(paper)
    d.rectangle([60, 60, w - 60, h - 60], outline=(30, 90, 60), width=10)
    d.rectangle([60, 60, w - 60, 420], fill=(46, 120, 84))
    d.text((w // 2, 180), 'SPRING FAIR', font=_font(130, True), fill='white', anchor='mm')
    d.text((w // 2, 320), f'{ORG}', font=_font(46), fill=(225, 245, 232), anchor='mm')
    d.text((w // 2, 540), 'Saturday 6 March · 10 am to 3 pm', font=_font(52, True),
           fill=(30, 60, 45), anchor='mm')
    d.text((w // 2, 620), 'Example Hall and the community garden', font=_font(40),
           fill=(60, 70, 65), anchor='mm')
    # A simple drawn motif: three flowers, no logos.
    for cx, colour in ((380, (235, 120, 90)), (640, (240, 190, 70)), (900, (150, 120, 210))):
        d.line([cx, 1010, cx, 860], fill=(60, 130, 80), width=10)
        for dx, dy in ((0, -50), (45, -15), (28, 40), (-28, 40), (-45, -15)):
            d.ellipse([cx + dx - 34, 800 + dy - 34, cx + dx + 34, 800 + dy + 34], fill=colour)
        d.ellipse([cx - 22, 778, cx + 22, 822], fill=(250, 235, 160))
    lines = ['Plant stalls · Bake sale · Raffle', 'Games for all ages',
             'Bring a friend, bring a bag']
    for i, text in enumerate(lines):
        d.text((w // 2, 1140 + i * 80), text, font=_font(46), fill=(40, 50, 45), anchor='mm')
    d.text((w // 2, 1480), 'Volunteers: ask Jo Testperson at the sign-in desk',
           font=_font(32), fill=(90, 95, 92), anchor='mm')

    # Photograph it: tilt, put it on a darker desk, soften, add grain and a shadow.
    tilted = paper.rotate(-2.2, resample=Image.BICUBIC, expand=True, fillcolor=(0, 0, 0))
    mask = Image.new('L', paper.size, 255).rotate(-2.2, resample=Image.BICUBIC, expand=True)
    desk = Image.new('RGB', (tilted.width + 160, tilted.height + 160), (118, 112, 104))
    shadow = Image.new('L', desk.size, 0)
    shadow.paste(mask, (96, 104))
    shadow = shadow.filter(ImageFilter.GaussianBlur(22))
    desk.paste(Image.new('RGB', desk.size, (70, 66, 60)), (0, 0), shadow)
    desk.paste(tilted, (80, 80), mask)
    # Uneven light, darker towards one corner.
    light = Image.linear_gradient('L').resize(desk.size).rotate(35, expand=False)
    desk = Image.composite(desk, Image.blend(desk, Image.new('RGB', desk.size, (0, 0, 0)), 0.22),
                           light.point(lambda v: 255 - v // 3))
    grain = Image.effect_noise(desk.size, 18).convert('RGB')
    desk = Image.blend(desk, grain, 0.05)
    desk = desk.filter(ImageFilter.GaussianBlur(0.7))
    desk.save(path, 'JPEG', quality=78)


def main():
    agenda(os.path.join(HERE, 'meeting-agenda.docx'))
    budget(os.path.join(HERE, 'budget.xlsx'))
    sign_in(os.path.join(HERE, 'sign-in-sheet.pdf'))
    flyer(os.path.join(HERE, 'flyer-scan.jpg'))
    for name in sorted(os.listdir(HERE)):
        if name.endswith(('.docx', '.xlsx', '.pdf', '.jpg')):
            print(f'{name:28} {os.path.getsize(os.path.join(HERE, name)):>8} bytes')


if __name__ == '__main__':
    main()
