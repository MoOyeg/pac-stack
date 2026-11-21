#!/usr/bin/env python3
"""One work item's path through PAC, as swimlanes: you (OpenProject), PAC (Temporal), the agents, Gitea and the
CI. Route failover, the scout pass and plan-only items are left out. Writes flow.drawio next to this script."""
import os
import sys

sys.path.insert(0, os.environ.get('RHDRAWIO', os.path.expanduser('~/.claude/skills/rh-drawio/files')))  # rhdrawio.py
from rhdrawio import *  # noqa: E402,F401,F403

HERE = os.path.dirname(os.path.abspath(__file__))
C_TRACKER, C_FORGE, C_CI, C_ENGINE, C_PAC = GREEN_50, RED_ORANGE_50, BLUE_50, PURPLE_50, INK  # as in gen_stack.py

W = 1880
d = Diagram('pac-stack-flow', 'pac-stack – a work item', width=W)
d.title("pac-stack · one work item's path",
        'From your tick to the merge. Route failover, the optional scout pass and plan-only items are left out')

LANES = [('You', 'OpenProject', C_TRACKER), ('PAC', 'Temporal workflows', C_ENGINE),
         ('Agents', 'implementer · reviewer', C_PAC), ('Gitea', 'pull request', C_FORGE),
         ('CI', 'Tekton', C_CI)]
TOP, LANE_H, HEAD_W = 100, 150, 170
X0 = 20 + HEAD_W + 20
STEPS = 10
PITCH = (W - 20 - X0) / STEPS
BW, BH = PITCH - 14, 104


def lane_y(name):
    return TOP + [n for n, _, _ in LANES].index(name) * LANE_H


for k, (name, sub, colour) in enumerate(LANES):
    y = TOP + k * LANE_H
    d.cell('', FONT + f"rounded=0;fillColor={PANEL_FILL if k % 2 == 0 else WHITE};strokeColor={GRAY_20};strokeWidth=1;",
           20, y, W - 40, LANE_H)
    d.cell('', FONT + f"rounded=0;fillColor={colour};strokeColor=none;", 20, y, 6, LANE_H)
    d.text(f'<b>{name}</b><br><font color="{QUIET}">{sub}</font>', 36, y, HEAD_W - 16, LANE_H, size=17)


def step(n, lane, label, dashed=False):
    colour = next(c for nm, _, c in LANES if nm == lane)
    x = X0 + n * PITCH + 7
    y = lane_y(lane) + (LANE_H - BH) / 2
    return d.box(label, x, y, BW, BH, stroke=colour, size=14, dashed=dashed, width=2)


def go(a, b, label='', dashed=False, extra=''):
    return d.edge(a, b, colour=INK, arrow='end', width=1.5 if dashed else 2, label=label, dashed=dashed,
                  extra='whiteSpace=nowrap;fontSize=13;' + extra)


tick = step(0, 'You', '<b>File a work item</b><br>exit criteria · scope<br>checks · base ref<br>tick <i>Run with agents</i>')
claim = step(1, 'PAC', '<b>Intake · claim</b><br>every 5 min<br>item → In progress')
prep = step(2, 'PAC', '<b>Prepare</b><br>checkout of base ref<br>branch pac/&lt;item&gt;')
impl = step(3, 'Agents', '<b>Implement</b><br>first healthy route<br>in the app\'s order')
verify = step(4, 'PAC', '<b>Verify</b><br>changes in scope?<br>checks pass?')
review = step(5, 'Agents', '<b>Review</b><br>another account<br>verdict per criterion')
pr = step(6, 'Gitea', '<b>Pull request</b><br>PAC pushes the branch<br>and opens it')
ci = step(7, 'CI', '<b>Test the merge</b><br>posts pac-ci/&lt;app&gt;<br>keeps a summary')
feedback = step(8, 'PAC', '<b>CI feedback</b><br>green and criteria met<br>→ In review')
merge = step(9, 'You', '<b>Merge</b><br>PAC sets the item<br>to Done')

go(tick, claim, extra="exitX=0.5;exitY=1;entryX=0;entryY=0.5;")
go(claim, prep)
go(prep, impl, extra="exitX=0.5;exitY=1;entryX=0;entryY=0.5;")
go(impl, verify, extra="exitX=1;exitY=0.5;entryX=0.5;entryY=1;")
go(verify, review, label='ok', extra="exitX=1;exitY=0.5;entryX=0;entryY=0.3;")
go(review, pr, label='GO', extra="exitX=1;exitY=0.6;entryX=0.5;entryY=0;")
go(pr, ci, extra="exitX=1;exitY=0.5;entryX=0.5;entryY=0;")
go(ci, feedback, label='status', extra="exitX=1;exitY=0.5;entryX=0.5;entryY=1;")
go(feedback, merge, extra="exitX=1;exitY=0.5;entryX=0.5;entryY=1;")

# loops back to the implementer
iy = lane_y('Agents') + LANE_H - 12
go(review, impl, label='changes requested · up to 3 rounds', dashed=True,
   extra=f"exitX=0.5;exitY=1;entryX=0.5;entryY=1;")
go(verify, impl, label='fix', dashed=True, extra="exitX=0;exitY=0.5;entryX=0.5;entryY=0;")

# when PAC needs you
decide = step(5, 'You', '<b>PAC asks you</b><br>NO_GO or blocked,<br>or out of rounds', dashed=True)
go(review, decide, dashed=True, extra="exitX=0.3;exitY=0;entryX=0.3;entryY=1;")
go(decide, review, label='your comment<br>is the ruling', dashed=True, extra="exitX=0.7;exitY=1;entryX=0.7;entryY=0;")
evidence = step(8, 'You', '<b>CI failed</b><br>evidence on the item:<br>failing tests · lint', dashed=True)
go(feedback, evidence, label='red', dashed=True, extra="exitX=0.5;exitY=0;entryX=0.5;entryY=1;")

y = TOP + len(LANES) * LANE_H + 24
d.text('<b>Solid</b> · the usual path &nbsp;&nbsp; <b>Dashed</b> · a loop, or PAC handing the decision back to you',
       20, y, W - 40, 26, size=15, colour=QUIET)
y = d.notes(20, y + 40, [
    'Each tick authorizes one run. PAC unticks the item when it claims it, and never closes it except after your merge.',
    'A route that hits a usage limit cools until its reset; the attempt moves to the next route, keeping its branch.',
    'While a PAC pull request is pending or red, Intake starts no new run for the item: a second PR would compete.',
], size=16)
d.save(os.path.join(HERE, 'flow.drawio'))
