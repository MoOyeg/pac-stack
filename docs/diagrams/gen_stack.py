#!/usr/bin/env python3
"""pac-stack on one host: the deployer, the containers on the target, and who talks to whom.
Ports are the defaults; per-container users, volumes and the Kubernetes objects inside k3s are left out.
Writes stack.drawio next to this script."""
import os
import sys

sys.path.insert(0, os.environ.get('RHDRAWIO', os.path.expanduser('~/.claude/skills/rh-drawio/files')))  # rhdrawio.py
from rhdrawio import *  # noqa: E402,F401,F403

HERE = os.path.dirname(os.path.abspath(__file__))
W = 1600
d = Diagram('pac-stack-overview', 'pac-stack – overview', width=W)
d.title('pac-stack · what runs where',
        'One host with systemd and Podman; every service a Quadlet container on the pac-stack network. '
        'Users, volumes and Kubernetes objects are left out')

# component colours, used in both pac-stack diagrams
C_TRACKER, C_FORGE, C_CI, C_ENGINE, C_SECRETS, C_PAC = GREEN_50, RED_ORANGE_50, BLUE_50, PURPLE_50, YELLOW_40, INK

# ---- left column: where you deploy from, who uses it, what the agents call ---------------------------------
LX, LW, TOP = 20, 290, 100
ws = d.panel(LX, TOP, LW, 230, DARK_GRAY, 'Your workstation')
d.icon('physical-client', LX + 16, TOP + 60)
deployer = d.box('<b>./deploy.sh</b><br>Ansible in a container<br>needs only Podman or Docker',
                 LX + 16, TOP + 140, LW - 32, 74, size=15)
users = d.icon('physical-users', LX + 115, TOP + 300)
d.text('<b>You and your team</b><br>in a browser', LX, TOP + 362, LW, 44, size=15, align='center')
vendors = d.icon('physical-cloud', LX + 110, TOP + 600)
d.text('<b>Agent CLI vendors</b><br>Claude · Codex · Antigravity', LX, TOP + 650, LW, 44, size=15, align='center')

# ---- the target host ---------------------------------------------------------------------------------------
HX = LX + LW + 90
HW = W - HX - 20
PAD, GAP, COLS = 16, 16, 5
CW = (HW - 2 * PAD - (COLS - 1) * GAP) / COLS


def col(n):
    return HX + PAD + n * (CW + GAP)


def span(a, b):
    return col(b) + CW - col(a)


AY, AH = TOP + 60, 170          # tracker, forge, CI
PY, PH = AY + AH + 130, 250     # PAC
TY, TH = PY + PH + 50, 80       # Temporal
MY, MH = TY + TH + 30, 100      # maintenance, secrets
host = d.panel(HX, TOP, HW, MY + MH + 20 - TOP, DARK_GRAY, 'Target host · systemd + Podman · network pac-stack')


def service(label, port, colour, x, w, y=AY, h=AH):
    b = d.box(label, x, y, w, h, stroke=colour, size=16, dashed=True, extra="verticalAlign=top;spacingTop=14;")
    d.text(port, x, y + h - 40, w, 30, size=14, colour=colour, align='center', mono=True)
    return b


GX, GW, SGAP = col(2) - 40, CW + 80, 110   # Gitea sits over the control worker
openproject = service('<b>OpenProject</b><br>work items · exit criteria<br>decisions · evidence',
                      ':8080', C_TRACKER, col(0), GX - SGAP - col(0))
gitea = service('<b>Gitea</b><br>repositories · pull requests<br>statuses · branch protection', ':3000',
                C_FORGE, GX, GW)
tekton = service('<b>Tekton in k3s</b><br>pipeline · Dashboard · pac-ci poller<br>CI pruner · storage guard',
                 ':9097 Dashboard (read-only)', C_CI, GX + GW + SGAP, col(4) + CW - (GX + GW + SGAP))
d.edge(tekton, gitea, colour=C_CI, label='tests PRs<br>posts statuses', arrow='end',
       extra="exitX=0;exitY=0.45;entryX=1;entryY=0.45;whiteSpace=nowrap;")

# ---- PAC ---------------------------------------------------------------------------------------------------
d.box('', HX + PAD, PY, HW - 2 * PAD, PH, stroke=C_PAC, fill=WHITE, width=2, arc=2)
d.text('PAC', HX + PAD + 16, PY + 8, 200, 34, size=22, bold=True)
IY, IH = PY + 56, PH - 76
d.box('', col(0) + 12, IY - 6, span(0, 1) - 12, IH + 12, stroke=QUIET, fill=PANEL_FILL, width=1.5, dashed=True)
d.text('pac-agents.slice · shared memory and process limits', col(0) + 26, IY, span(0, 1) - 40, 22, size=14,
       colour=QUIET)
agents = d.box('<b>Agent workers</b> · one container per pool<br>pac-agent-&lt;cli&gt;-&lt;account&gt;-&lt;pool&gt;'
               '<br>agent CLIs and their logins · no credentials',
               col(0) + 26, IY + 30, span(0, 1) - 40, IH - 44, stroke=C_PAC, size=15)
control = d.box('<b>Control worker</b><br>workflows · tracker · git<br>holds the API key and<br>the publisher\'s token',
                col(2), IY, CW, IH, stroke=C_PAC, size=15)
sync = d.box('<b>Mirror sync</b><br>read-only mirrors of<br>the app repositories<br>(timer · 10 min)', col(3), IY, CW, IH,
             stroke=C_PAC, size=15)
api = d.box('<b>Control API</b><br>Routes panel<br>pause · resume routes<br><font face="Red Hat Mono">:8480</font>',
            col(4), IY, CW, IH, stroke=C_PAC, size=15)

d.edge(control, openproject, colour=C_TRACKER, arrow='end', orthogonal=False, label='items · comments<br>evidence',
       extra="exitX=0.2;exitY=0;entryX=0.8;entryY=1;whiteSpace=nowrap;")
d.edge(control, gitea, colour=C_FORGE, arrow='end', orthogonal=False, label='branches · PRs',
       extra="exitX=0.5;exitY=0;entryX=0.5;entryY=1;whiteSpace=nowrap;")
d.edge(control, tekton, colour=C_CI, arrow='end', orthogonal=False, label='reads CI evidence',
       extra="exitX=0.8;exitY=0;entryX=0.25;entryY=1;whiteSpace=nowrap;")

# ---- Temporal ----------------------------------------------------------------------------------------------
temporal = d.box('<b>Temporal</b> · server, PostgreSQL, Web UI · holds every run\'s state · one task queue per pool'
                 '<br><font face="Red Hat Mono">UI :8233 (read-only) · gRPC :7233 (this host only)</font>',
                 HX + PAD, TY, HW - 2 * PAD, TH, stroke=C_ENGINE, size=16, dashed=True)
for src, x in ((agents, 0.5), (control, 0.5), (api, 0.5)):
    d.edge(src, temporal, colour=C_ENGINE, arrow='both', orthogonal=False,
           extra=f"exitX={x};exitY=1;whiteSpace=nowrap;")

# ---- maintenance and secrets ------------------------------------------------------------------------------
d.box('<b>Maintenance timers</b><br>closed Temporal workflows · 30 min &nbsp;·&nbsp; merged branches · daily'
      ' &nbsp;·&nbsp; dangling images · weekly', col(0), MY, span(0, 2), MH, stroke=QUIET, size=15, width=1.5)
openbao = service('<b>OpenBao</b><br>secret store', ':8200', C_SECRETS, col(3), CW, MY, MH)
secrets = d.box('<b>Podman secrets</b><br>what containers read<br>(root-only files if no OpenBao)', col(4), MY, CW, MH,
                stroke=C_SECRETS, size=14, width=1.5)
d.edge(openbao, secrets, colour=C_SECRETS, arrow='end', extra="exitX=1;exitY=0.5;entryX=0;entryY=0.5;whiteSpace=nowrap;")

# ---- outside the host ---------------------------------------------------------------------------------------
d.edge(deployer, host, colour=INK, arrow='end', width=2, label='SSH · sudo', orthogonal=False,
       extra="exitX=1;exitY=0.5;entryX=0;entryY=0.24;whiteSpace=nowrap;")
d.edge(users, host, colour=BLUE_40, arrow='end', width=2, label='web UIs', orthogonal=False,
       extra="exitX=1;exitY=0.5;entryX=0;entryY=0.37;whiteSpace=nowrap;")
d.edge(agents, vendors, colour=BLUE_40, arrow='end', width=2, label='model calls', orthogonal=True,
       extra="exitX=0;exitY=0.6;entryX=1;entryY=0.5;whiteSpace=nowrap;")

y = d.legend(20, MY + MH + 50, [
    (C_TRACKER, 'Tracker'), (C_FORGE, 'Forge'), (C_CI, 'CI'), (C_ENGINE, 'Workflow engine'),
    (C_SECRETS, 'Secrets'), (BLUE_40, 'From outside the host'),
], col_w=230)
d.notes(20, y + 6, [
    'Dashed outline · optional component: turn it off and point PAC at an existing service instead.',
    'Agents never hold a credential: the control worker commits, pushes and talks to the tracker for them.',
    'Every container also joins the pac-stack network; only the ports shown are published.',
], size=16)
d.save(os.path.join(HERE, 'stack.drawio'))
