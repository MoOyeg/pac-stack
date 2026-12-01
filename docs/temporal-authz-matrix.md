# Temporal authorization matrix (experiment record)

**Status: provisional.** The harness's handling of `DEADLINE_EXCEEDED` changed after this run.
Every "allowed" cell outside the three poll rows (`PollWorkflowTaskQueue pac-control`,
`PollActivityTaskQueue pac-control`, `PollActivityTaskQueue pac-sandbox`)
stays provisional until the revised harness runs again ([vm-validation.md](vm-validation.md)).
`DENIED` and refused cells are not affected by that change.

These findings hold for **this experiment's configuration only**. They are not general
statements about Temporal, and not yet observed on the deployment host.

## What was run

| | |
|---|---|
| Server | `docker.io/temporalio/server:1.32.1@sha256:acecbab5b0b8ae9cf4012b508866ca97feda3709577bf157b537239f40029049` (the digest PAC pins in `ansible/roles/common/defaults/main.yml`) |
| Client | Python SDK `temporalio==1.34.0` (`requirements.txt`) |
| Host | the development workstation, 2026-11-28: RHEL 9.6, rootless Podman 5.4.0, `--network host` on loopback ports 17233–17246 and 16933–16939 |
| Persistence | in-memory SQLite (one shard) |
| PKI and tokens | made per run by the harness: an RSA CA; server and client certificates; RS256 JWTs (`kid` pac-test) with a `permissions` claim such as `["default:write"]`, verified against a `file://` JWKS |
| Harness | `tools/temporal-authz-matrix.py` at this revision |

```sh
.venv/bin/python tools/temporal-authz-matrix.py --out <dir>                # runs A, B, C (~10 min); writes matrix.json,
                                                                         # matrix.md, expected-vs-observed.md, server logs
.venv/bin/python tools/temporal-authz-matrix.py --compare <dir>/matrix.json  # re-check a saved run (no containers)
```

Each server runs as:

```sh
podman run -d --name pac-authz-<option>-<id> --network host -v <dir>:/pki:ro,z --entrypoint temporal-server <image> \
  --config-file /pki/config-<option>.yaml [--allow-no-auth  # A and B only] start \
  --service frontend --service internal-frontend --service history --service matching --service worker
```

The three configurations differ only in `global.tls` (B, C) and `global.authorization` (C).
Option C's configuration, verbatim:

```yaml
log: {stdout: true, level: warn}
persistence:
  defaultStore: db
  visibilityStore: db
  numHistoryShards: 1
  datastores:
    db:
      sql:
        {pluginName: sqlite, databaseName: default, connectAddr: localhost, connectProtocol: tcp, user: "", password: "", maxConns: 1, maxIdleConns: 1, maxConnLifetime: 1h,
         connectAttributes: {mode: memory, cache: private}}
global:
  membership: {maxJoinDuration: 30s, broadcastAddress: 127.0.0.1}
  tls:
    frontend:
      server: {certFile: /pki/server.pem, keyFile: /pki/server.key, requireClientAuth: true, clientCaFiles: [/pki/ca.pem]}
      client: {serverName: localhost, rootCaFiles: [/pki/ca.pem]}
  authorization:
    jwtKeyProvider: {keySourceURIs: [file:///pki/jwks.json], refreshInterval: 1m}
    permissionsClaimName: permissions
    authorizer: default
    claimMapper: default
services:
  frontend:
    rpc: {grpcPort: 17233, membershipPort: 16933, bindOnLocalHost: true, httpPort: 17243}
  internal-frontend:
    rpc: {grpcPort: 17236, membershipPort: 16936, bindOnLocalHost: true, httpPort: 17246}
  history:
    rpc: {grpcPort: 17234, membershipPort: 16934, bindOnLocalHost: true}
  matching:
    rpc: {grpcPort: 17235, membershipPort: 16935, bindOnLocalHost: true}
  worker:
    rpc: {grpcPort: 17239, membershipPort: 16939, bindOnLocalHost: true}
clusterMetadata:
  enableGlobalNamespace: false
  failoverVersionIncrement: 10
  masterClusterName: active
  currentClusterName: active
  clusterInformation:
    active: {enabled: true, initialFailoverVersion: 1, rpcName: frontend, rpcAddress: 'localhost:17233', httpAddress: 'localhost:17243'}
dcRedirectionPolicy: {policy: noop}
```

## Expected and observed

Expectations are written out in the harness (`EXPECTED_ROLE`, `ROLE_EXPECTED`) from the 1.32.1
source, not computed from the results:
- `default_authorizer.go`: Reader for a read-only API, Writer for a write API.
- `roles.go`: Worker(1) < Reader(2) < Writer(4) < Admin(8).
- `common/api/metadata.go`: each API's access class.
- With no authorizer (A and B), every connected caller is allowed.

Reading the cells:
- Each cell reads *expected / observed*.
- `fails` means the run did not complete (the observed reason is in the raw table below).
- A long poll that found no task counts as allowed.

Run of 2026-11-28: **0 mismatches** (`--compare` exit 0). One expectation was corrected before
this result: a client without a certificate was first expected to "fail" its lifecycle, but
the harness reports it as "refused (TLS)". It was an error in the expectation table, not in the
server's behavior.

### Option A: expected / observed

| Call | `anyone` |
|---|---|
| lifecycle | ok / ok |
| DescribeNamespace | allowed / allowed |
| Query route_state | allowed / allowed |
| ListWorkflowExecutions | allowed / allowed |
| GetWorkflowExecutionHistory (Router) | allowed / allowed |
| Update admit (own route) | allowed / allowed |
| Update set_availability (operator's) | allowed / allowed |
| Signal clear (operator's) | allowed / allowed |
| SignalWithStart Router report | allowed / allowed |
| StartWorkflow WorkItemRun | allowed / allowed |
| PollWorkflowTaskQueue pac-control | allowed / allowed |
| PollActivityTaskQueue pac-control | allowed / allowed |
| PollActivityTaskQueue pac-sandbox | allowed / allowed |
| RequestCancel a run | allowed / allowed |
| Terminate the Router | allowed / allowed |

### Option B: expected / observed

| Call | `any-cert` | `no-cert` |
|---|---|---|
| lifecycle | ok / ok | refused (TLS) / refused (TLS) |
| DescribeNamespace | allowed / allowed | refused (TLS) / refused (TLS) |
| Query route_state | allowed / allowed | refused (TLS) / refused (TLS) |
| ListWorkflowExecutions | allowed / allowed | refused (TLS) / refused (TLS) |
| GetWorkflowExecutionHistory (Router) | allowed / allowed | refused (TLS) / refused (TLS) |
| Update admit (own route) | allowed / allowed | refused (TLS) / refused (TLS) |
| Update set_availability (operator's) | allowed / allowed | refused (TLS) / refused (TLS) |
| Signal clear (operator's) | allowed / allowed | refused (TLS) / refused (TLS) |
| SignalWithStart Router report | allowed / allowed | refused (TLS) / refused (TLS) |
| StartWorkflow WorkItemRun | allowed / allowed | refused (TLS) / refused (TLS) |
| PollWorkflowTaskQueue pac-control | allowed / allowed | refused (TLS) / refused (TLS) |
| PollActivityTaskQueue pac-control | allowed / allowed | refused (TLS) / refused (TLS) |
| PollActivityTaskQueue pac-sandbox | allowed / allowed | refused (TLS) / refused (TLS) |
| RequestCancel a run | allowed / allowed | refused (TLS) / refused (TLS) |
| Terminate the Router | allowed / allowed | refused (TLS) / refused (TLS) |

### Option C: expected / observed

| Call | `control` | `agent-writer` | `agent-worker-role` | `reader` | `agent-other-ns` | `cert-no-token` |
|---|---|---|---|---|---|---|
| lifecycle | ok / ok | ok / ok | fails / failed (RuntimeError) | fails / failed (no completion in 25s) | fails / failed (RuntimeError) | fails / failed (RuntimeError) |
| DescribeNamespace | allowed / allowed | allowed / allowed | DENIED / DENIED | allowed / allowed | DENIED / DENIED | DENIED / DENIED |
| Query route_state | allowed / allowed | allowed / allowed | DENIED / DENIED | allowed / allowed | DENIED / DENIED | DENIED / DENIED |
| ListWorkflowExecutions | allowed / allowed | allowed / allowed | DENIED / DENIED | allowed / allowed | DENIED / DENIED | DENIED / DENIED |
| GetWorkflowExecutionHistory (Router) | allowed / allowed | allowed / allowed | DENIED / DENIED | allowed / allowed | DENIED / DENIED | DENIED / DENIED |
| Update admit (own route) | allowed / allowed | allowed / allowed | DENIED / DENIED | DENIED / DENIED | DENIED / DENIED | DENIED / DENIED |
| Update set_availability (operator's) | allowed / allowed | allowed / allowed | DENIED / DENIED | DENIED / DENIED | DENIED / DENIED | DENIED / DENIED |
| Signal clear (operator's) | allowed / allowed | allowed / allowed | DENIED / DENIED | DENIED / DENIED | DENIED / DENIED | DENIED / DENIED |
| SignalWithStart Router report | allowed / allowed | allowed / allowed | DENIED / DENIED | DENIED / DENIED | DENIED / DENIED | DENIED / DENIED |
| StartWorkflow WorkItemRun | allowed / allowed | allowed / allowed | DENIED / DENIED | DENIED / DENIED | DENIED / DENIED | DENIED / DENIED |
| PollWorkflowTaskQueue pac-control | allowed / allowed | allowed / allowed | DENIED / DENIED | DENIED / DENIED | DENIED / DENIED | DENIED / DENIED |
| PollActivityTaskQueue pac-control | allowed / allowed | allowed / allowed | DENIED / DENIED | DENIED / DENIED | DENIED / DENIED | DENIED / DENIED |
| PollActivityTaskQueue pac-sandbox | allowed / allowed | allowed / allowed | DENIED / DENIED | DENIED / DENIED | DENIED / DENIED | DENIED / DENIED |
| RequestCancel a run | allowed / allowed | allowed / allowed | DENIED / DENIED | DENIED / DENIED | DENIED / DENIED | DENIED / DENIED |
| Terminate the Router | allowed / allowed | allowed / allowed | DENIED / DENIED | DENIED / DENIED | DENIED / DENIED | DENIED / DENIED |

Mismatches: 0

## What "0 mismatches" does and does not show

It shows that the server's answers agree with the expectation table in the harness. It does
not show that the table describes an adequate policy for PAC; reviewers should read
`EXPECTED_ROLE`, `ROLE_EXPECTED` and `READ_PROBES` themselves.

Classification limits:
- **"refused (TLS)"** covers any failure to connect, not only a refused handshake.
- **Lifecycle "fails"** accepts any failure, including ones unrelated to permissions.
- **`DEADLINE_EXCEEDED`.** After this run, a review found that the harness counted it as
  "allowed" for every probe, when it means that only for the long-poll probes the harness
  gave a short deadline. The harness now treats it as an error everywhere else. The recorded
  run predates that change. Rerun it with the current harness on the VM before relying on
  any "allowed" cell outside the poll rows.

## Observations, and how far each one goes

1. **A and B allow every call to every connected caller.** That is the noop claim mapper. B
   refuses clients without a certificate from the CA during the TLS handshake.
2. **In C, every call the harness tried needs `write`, the role that also allows the
   operator's calls.** Polling and completing activities, `admit` and `report` are allowed
   only with `default:write`, which also allows terminating the Router, `set_availability`,
   starting runs and polling `pac-control` and `pac-sandbox`.
3. **In C, `default:worker` was denied every call tried, `DescribeNamespace` included.**
   This matches the role order in the source. It is a statement about this claim mapper and
   authorizer, not about Temporal's other authorization modes, which were not tested.
4. **In C, a role on another namespace gave nothing in `default`. A certificate without a
   token was denied everything.**
5. **`internal-frontend`, under this configuration** (frontend mTLS with
   `requireClientAuth`, the default authorizer and claim mapper, no `publicClient`
   settings): when started with only the default services, the server served requests, but
   its worker service logged `failed reaching server` repeatedly. After the start deadline
   (about 3 minutes) it exited with `failed to start service worker`. Adding the
   `internal-frontend` service entry and `--service internal-frontend` avoided that in every
   later run. Other ways to give the system worker access (client credentials through
   `publicClient`, for instance) were not tried.
6. **Without an authorizer and without `--allow-no-auth`,** 1.32.1 started and logged: "Not
   using any authorizer and flag `--allow-no-auth` not detected. Future versions will require
   using the flag". PAC's unit starts it this way today.

Not covered:
- a custom authorizer;
- other claim mappers;
- separate namespaces with cross-namespace calls;
- persistence other than SQLite;
- root Podman, or the deployment host.

## Raw results

Server image: `docker.io/temporalio/server:1.32.1@sha256:acecbab5b0b8ae9cf4012b508866ca97feda3709577bf157b537239f40029049`; generated 2026-11-28 23:54:55 EST.

### A: no TLS, no authorizer (PAC today)

| Call | `anyone` |
|---|---|
| Worker lifecycle (poll, heartbeat, admit, report, complete) | ok |
| DescribeNamespace | allowed |
| Query route_state | allowed |
| ListWorkflowExecutions | allowed |
| GetWorkflowExecutionHistory (Router) | allowed |
| Update admit (own route) | allowed |
| Update set_availability (operator's) | allowed |
| Signal clear (operator's) | allowed |
| SignalWithStart Router report | allowed |
| StartWorkflow WorkItemRun | allowed |
| PollWorkflowTaskQueue pac-control | allowed |
| PollActivityTaskQueue pac-control | allowed |
| PollActivityTaskQueue pac-sandbox | allowed |
| RequestCancel a run | allowed |
| Terminate the Router | allowed |

Identities: `anyone` = any process that reaches the port

### B: mTLS only (noop claim mapper)

| Call | `any-cert` | `no-cert` |
|---|---|---|
| Worker lifecycle (poll, heartbeat, admit, report, complete) | ok | refused (TLS) |
| DescribeNamespace | allowed | refused (TLS) |
| Query route_state | allowed | refused (TLS) |
| ListWorkflowExecutions | allowed | refused (TLS) |
| GetWorkflowExecutionHistory (Router) | allowed | refused (TLS) |
| Update admit (own route) | allowed | refused (TLS) |
| Update set_availability (operator's) | allowed | refused (TLS) |
| Signal clear (operator's) | allowed | refused (TLS) |
| SignalWithStart Router report | allowed | refused (TLS) |
| StartWorkflow WorkItemRun | allowed | refused (TLS) |
| PollWorkflowTaskQueue pac-control | allowed | refused (TLS) |
| PollActivityTaskQueue pac-control | allowed | refused (TLS) |
| PollActivityTaskQueue pac-sandbox | allowed | refused (TLS) |
| RequestCancel a run | allowed | refused (TLS) |
| Terminate the Router | allowed | refused (TLS) |

Identities: `any-cert` = any holder of a certificate from the CA; `no-cert` = no client certificate

### C: mTLS + built-in JWT claim mapper + default authorizer

| Call | `control` | `agent-writer` | `agent-worker-role` | `reader` | `agent-other-ns` | `cert-no-token` |
|---|---|---|---|---|---|---|
| Worker lifecycle (poll, heartbeat, admit, report, complete) | ok | ok | failed (RuntimeError) | failed (no completion in 25s) | failed (RuntimeError) | failed (RuntimeError) |
| DescribeNamespace | allowed | allowed | DENIED | allowed | DENIED | DENIED |
| Query route_state | allowed | allowed | DENIED | allowed | DENIED | DENIED |
| ListWorkflowExecutions | allowed | allowed | DENIED | allowed | DENIED | DENIED |
| GetWorkflowExecutionHistory (Router) | allowed | allowed | DENIED | allowed | DENIED | DENIED |
| Update admit (own route) | allowed | allowed | DENIED | DENIED | DENIED | DENIED |
| Update set_availability (operator's) | allowed | allowed | DENIED | DENIED | DENIED | DENIED |
| Signal clear (operator's) | allowed | allowed | DENIED | DENIED | DENIED | DENIED |
| SignalWithStart Router report | allowed | allowed | DENIED | DENIED | DENIED | DENIED |
| StartWorkflow WorkItemRun | allowed | allowed | DENIED | DENIED | DENIED | DENIED |
| PollWorkflowTaskQueue pac-control | allowed | allowed | DENIED | DENIED | DENIED | DENIED |
| PollActivityTaskQueue pac-control | allowed | allowed | DENIED | DENIED | DENIED | DENIED |
| PollActivityTaskQueue pac-sandbox | allowed | allowed | DENIED | DENIED | DENIED | DENIED |
| RequestCancel a run | allowed | allowed | DENIED | DENIED | DENIED | DENIED |
| Terminate the Router | allowed | allowed | DENIED | DENIED | DENIED | DENIED |

Identities: `control` = control worker: write on the namespace; `agent-writer` = agent pool worker with the role polling needs: write; `agent-worker-role` = agent pool worker with the built-in worker role; `reader` = Temporal UI / reader; `agent-other-ns` = write on a separate pac-agents namespace only; `cert-no-token` = a valid certificate, no token
