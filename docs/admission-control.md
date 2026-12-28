# Admission control for Azure Foundry deployments

This page explains how the proxy decides when a request may go to Azure, and why it works
that way. [Rate limiting](rate-limiting.md) describes the behaviour from a user's point of
view, and the [LiteLLM primer](litellm-primer.md) explains the LiteLLM concepts used here.

## Main decisions

- Capacity is reserved before a request is sent, not only checked. Concurrent requests
  therefore cannot use the same free capacity.
- Usage is counted over a sliding window, because Azure does not promise that capacity
  returns at a minute boundary.
- The rate-limit headers of Azure's responses correct the budget, because they also show
  the usage of other clients and temporary reductions of the limit.
- The size of a request is estimated before it is sent, so that one that can never fit is
  refused at once instead of waiting.
- The controller is the only part that resends requests. LiteLLM's retries, stream replay
  and fallbacks are switched off, because they would send requests that were never admitted.
- A request that may already have run is never sent again.

LiteLLM's own limiter, `enforce_model_rate_limits`, is not used: it counts tokens only
after a request has succeeded, and frees every waiting request at the same minute boundary.

## Assumptions about Azure

[Azure's quota documentation](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/quota)
states that:

- Token limits count the actual input and generated tokens, not `max_output_tokens`.
  Reserving `max_output_tokens` is therefore not the default: with Copilot's ceiling of
  128,000 output tokens it would admit about one request per minute on a deployment with
  250,000 TPM (tokens per minute).
- RPM (requests per minute) is evaluated over a short period, typically 1 or 10
  seconds, and unsuccessful requests
  count too.
- Responses carry `x-ratelimit-limit-*`, `x-ratelimit-remaining-*`, `x-ratelimit-reset-*`
  and `retry-after-ms`. A reported limit below the configured one is a temporary reduction.
- Some 429s report a lack of backend capacity rather than an exhausted quota. The message of
  a quota 429 does not say whether tokens or requests ran out.

Azure does not document the following, so the proxy assumes that:

- input is counted when a request arrives and output when it completes, the headers describe
  the counter at arrival, and a rejected request costs one request and no tokens. For a
  deployment that counts the requested maximum output instead, there is
  `output_reservation: maximum`;
- a bare number in `x-ratelimit-reset-*` means seconds. Durations such as `6m0s` or `20ms`
  are read too, and the value is capped at 60 seconds, the length of the window;
- the tokenizer of the deployed models is close to `o200k_base`. Reported usage corrects the
  difference, and refusals keep a tolerance.

Clients may resend the whole conversation or use `previous_response_id`; both are handled.
The `continuation_known` and `continuation_unknown` counters in `mintweir status` show which
one a session uses.

## What the design needs from LiteLLM

- The complete request body is available before the request is sent, and Azure's headers
  before the first byte of a stream.
- When a Responses stream ends without usage, LiteLLM fills in its own estimate, counted
  from the text alone. The proxy marks these, so that they are not taken for Azure's
  figures.
- A stream whose client disconnects is reported as a success, with usage that LiteLLM
  counted from the part it relayed. The proxy keeps the reservation instead, because Azure
  may have used more.
- LiteLLM encrypts response identifiers, so the one a client holds can differ from the one a
  callback sees. Continuations are matched on Azure's identifier, which both decode to.
- The `o200k_base` tokenizer is bundled, so it works offline, and it releases Python's
  global interpreter lock while it encodes, so large bodies can be counted in worker
  threads.
- The router can block a deployment for a few seconds, for example [after a
  401](litellm-primer.md#4-router-choosing-a-deployment). Its `RouterRateLimitError` is
  treated as a refusal that never reached Azure, and its cooldown is honored.

## Design

The code is split by responsibility so that the accounting can be tested
with a fake clock and without LiteLLM. The modules are in `mintweir/proxy/server/`,
and telemetry in `mintweir/proxy/telemetry/`.

| Module | Responsibility |
| --- | --- |
| `ratelimit.py` | Parse rate-limit headers and retry hints; classify 429s; compute backoff. |
| `budget.py` | One deployment's sliding-window accounting. Synchronous and clock-free: every method takes the time as an argument. |
| `estimate.py` | Estimate a request's token cost and calibrate the estimate against reported usage. |
| `admission.py` | Clock, settings, the per-deployment fair queue, reservations and diagnostics. |
| `counting.py` | Count large bodies in a fixed number of worker threads. |
| `backoff.py` | LiteLLM integration: the `route_request` wrapper, retry loop and callbacks. |
| `response.py` | Typed decisions on dispatch failures: which may be resent, which never. |
| `outcomes.py` | Bounded outcome and failure labels, and the one result of each request. |
| `trace.py`, `writer.py` in `telemetry/` | Optional numeric observations of a request, and the private files they go to. |

### Accounting model

Each deployment keeps a log of charges, ordered by admission sequence number
and, because charges are only ever appended at the current time, by time too.
A charge records its time, its token cost, the part of that cost Azure counts
on arrival (the input), whether it has settled, whether it counts as a request,
and the fairness flow it belongs to. Admission requires all of the following at
the same instant:

- Tokens charged in the last 61 seconds (a minute plus a one-second guard for
  the delay between admission and Azure's receipt) plus the new cost stay
  within the *effective* TPM: the configured limit, which is Azure's deployment
  limit or a lower local cap, lowered while Azure reports a temporary
  reduction. A sliding window that never exceeds the limit also never exceeds
  it in any fixed minute, whatever that minute's alignment, so the model does
  not need to know when Azure's window starts.
- The same tokens plus the usage of other clients that Azure's headers reveal
  stay within *Azure's* limit: its reported `x-ratelimit-limit-tokens` when that
  is above the effective limit (a local cap), and the effective limit
  otherwise.
- Requests in the last 61 seconds stay below the effective RPM, and requests in
  the last 1 and 10 seconds, each plus a 50 ms guard, stay below RPM/60 and
  RPM/6 (at least one). These short windows pace bursts the way Azure's
  documented enforcement does. Other clients' requests count against Azure's
  RPM in the minute window.
- No 429 cooldown is active.

Every window drops a charge at the same instant, so a charge that is never
settled cannot hold capacity for more than 61 seconds. This bounds the damage
of any accounting leak. Three durations differ: the proxy's own
ledger covers 61 seconds; Azure's headers are compared with the last 60; and a
reservation whose end is never reported stays registered for a lease of 1,800
seconds, long after its charge has stopped counting, so that usage reported late
can still settle it.

When a request settles, its charge keeps the reported input at the admission
time, and its reported output becomes a new charge at the time of the
response. Azure counts generated tokens, which exist only after the admission,
so the output leaves the window a minute after the response.

A sliding window that never exceeds the limit is also safe if Azure uses a
token bucket that refills at TPM/60 per second instead of a window, provided
the bucket holds at least one minute's worth, TPM tokens: a bucket
of that size only runs dry when usage over some interval exceeds TPM plus the
refill over that interval, and over any interval of up to 60 seconds the
window already caps usage at TPM. A smaller bucket would refuse bursts the
window allows; the 1 and 10 second request windows are the only burst pacing.

To find when a waiting request can start, the budget uses the fact that every
constraint only loosens while no new request is admitted: charges leave the
windows, other clients' usage expires, and reductions expire. The earliest
start is therefore one of those events, the first after which the request fits,
and a binary search finds it. Because fitting is also monotone in cost, the
timer only needs that answer for the head of the queue and for the cheapest
other waiter.

A scheduling pass asks many such questions at one instant, and everything else on the event
loop waits for it, other deployments included. Each pass therefore sums the charges once,
into a `Forecast`, and answers from that, which keeps a pass within a few milliseconds even
with thousands of recent charges.

A request that a forecast promises to fit at some time must not be refused when
that time comes. All windows therefore compute the same sum, the charge's time
plus the width, instead of comparing differences that round differently.

A charge records whether its tokens are reported usage. Only then is all of
it taken as counted by Azure; of a request still running, or one that ended
without usage after a timeout or a disconnect, only the input is. The rest of
such a reservation is this proxy's caution, and counting it as seen would hide
other clients' usage. The input part of a reservation is the best estimate of
the input, without the 10% safety margin, for the same reason.

### Azure observations

A response's headers describe Azure's counter when it received that request,
at about its admission. They are compared with the charges this proxy had sent
by then, over Azure's 60-second window, so a slow response is not compared
with a window that has since moved on. Charges stay in the log two minutes
longer than any window for that purpose. Of a request still in flight, Azure
has counted only the input; of a settled one, the reported usage. Requests
admitted after the observed one were not included, so charges with a higher
sequence number are left out. An observation with a lower sequence number than
the stored one is older and does not replace it, which keeps out-of-order
responses from rolling the estimate back.

A completed response is applied as one event: first its usage replaces the
reservation, then its headers are compared with that ledger, and only then is
the queue served. Serving it in between would give away capacity that the very
same response reports as used by others.

What Azure counted beyond that is other clients' usage. It is held until
Azure's reset time when Azure gives one, and otherwise for one window, because
steady outside traffic keeps the window as full as it was; a newer response
replaces it. If no response confirms it within a minute it is dropped, so that
a proxy blocked only by it sends a request and learns again.

For a converted Chat Completions stream, the headers are read from the Responses stream
inside it. Only the `llm_provider-` copies of the headers are read. LiteLLM copies every
upstream header under that prefix, while the unprefixed `x-ratelimit-*` names can come from
LiteLLM's router, which fills them from its own per-minute counter when Azure sent none.

An `x-ratelimit-limit-*` value below the configured limit is recorded as a
temporary reduction. Newer observations refresh or clear it, and it expires
after `reduction_hold_seconds` without confirmation. Limits are never raised
above the configured value. Without a configured limit, the highest one Azure
has reported stands in for it, for TPM and RPM alike. A lower report is then a
reduction that expires as well, so a request that waits for more than the
reduced limit allows starts again without needing another response to say so.

Headers are upstream input. A number with more than 15 digits is ignored, as is
a retry hint beyond a week, without losing the other headers. Nothing in a
response's metadata can fail the request or strand its reservation.

### Estimation

The estimator walks the request body and collects the model-visible text:
instructions, messages, tool calls and their outputs, and reasoning summaries.
It counts that text with the bundled `o200k_base` tokenizer, each content part
on its own, since the API frames them separately. Tool definitions and
output schemas are counted the same way but kept apart, because Azure
presents them to the model in its own format; encrypted reasoning is counted
by its decoded size. Per deployment, an exponentially weighted ratio of
reported `input_tokens` to this count corrects the systematic error after a
few responses. It learns only from requests whose whole input is in the body:
no continuation, no images and no files. Otherwise the error of the other
parts, such as a 100,000-token remembered context, would be credited to a few
hundred tokens of new text and multiplied accordingly.

A body with more than 32 KB of material goes to a worker thread, for the walk
as well as the count. Text, schemas, reasoning and the number of elements all
count towards that limit, and the walk stops as soon as it is passed, so finding
out costs no more than a small body does. There are four workers, and an
executor's own queue is never used, because it has no limit and keeps every body
alive: a request beyond the fourth waits for a worker in its deployment's
bounded queue. The wait limit runs from the request's arrival, so counting is
part of it. A cancelled request leaves at once, but its worker counts as busy
until it really is done. With a wait limit of zero there is no time to wait for
a worker; a large body is then estimated from its bytes.

If the tokenizer cannot be loaded, or fails on a body (a million spaces in a row
make it panic), UTF-8 bytes at 3 per token stand in. That errs high for prose
and code, which is safe for a reservation, but bytes give no lower bound: a line
of 80 `=` signs is one token. Without a tokenizer, text therefore never
contributes to a refusal. A body nested too deeply to walk is reserved for by
the bytes of its strings.

Images and inline files are estimated apart from the text. An image costs a configurable
fixed amount (1,536 tokens by default, 85 at low detail). An inline file costs its decoded
size at 12 bytes per token. That is a rough assumption: Azure bills what the model sees,
such as a PDF's extracted text and page images, and no published figure maps file bytes to
tokens.

For `previous_response_id`, the controller remembers the context size of each response it
served, in a bounded map keyed by the upstream response id. The size is the reported input
plus the output without its reasoning tokens, because reasoning is billed as output but is
generally not carried into the next turn, and without the instructions, since OpenAI
documents that a continuation does not carry them over. A continuation is charged that
remembered size plus its new input. An unknown id is marked `partial` and charged at least
the median recent input of the deployment, as is a request that names a stored prompt or
item.

Output is reserved by policy: `observed` (default) reserves the 90th percentile
of recently reported output tokens for the same reasoning effort, `maximum`
reserves `max_output_tokens`, and `none` reserves nothing. A safety margin
(default 10%) is added to the input. Every reservation is reconciled against
reported usage, so the choice affects only how much is held while a request
runs. Only a response's own usage teaches the estimator; the shared
`x-ratelimit-*` counters say nothing about a single request's output.

### Admission outcomes

- **Fits now:** reserve and dispatch.
- **Temporary exhaustion:** wait in the deployment's queue.
- **Larger than the TPM budget:** if the text the request certainly holds
  exceeds the configured TPM, the proxy returns HTTP 413 at once with
  diagnostics. If only the reservation does not fit, it is clamped to the TPM so
  that the request can run in an empty window.
- **Context overflow:** if a context limit is known (policy `context_tokens`,
  or LiteLLM's model map for the base model) and the same text exceeds it, the
  proxy returns HTTP 400 `context_length_exceeded`, the code OpenAI-compatible
  clients recognize.

With `truncation: "auto"` Azure shortens the context itself, so such a request
is refused for neither reason. The proxy never truncates anything.

A refusal is final, and an estimate good enough for a reservation is not good
enough for that. The bound counts only the fields whose text the model certainly
reads in this request: instructions, message text, and the arguments and results
of function and custom tools. Everything else is reserved for but counts for
nothing:

- images and files, whose token cost depends on the model (computer-use
  screenshots and generated images sent back are images too);
- tool schemas, also inside an MCP (Model Context Protocol) tool list, search
  results, web sources and citations, which Azure renders in its own way or not
  at all;
- encrypted reasoning and reasoning summaries, which it may not bill again;
- per-item framing, guessed context, and item types this version does not know;
- the context behind `previous_response_id`. Its size was reported by Azure, but
  the service can compact or prune it before the next turn.

The counted text is scaled down if calibration found the deployment counts fewer tokens than
`o200k_base`, less a 10% tolerance. How the parts are joined matters as well, in both
directions: 2,000 parts of `a` are 2,000 tokens separately and 250 joined, while 500 pairs
of `adda` and `forward` are 1,000 separately and 2,000 joined. The bound takes the smaller
count. It is not exact, since neither the deployed tokenizer nor Azure's serialization is
published, but it makes a wrong refusal unlikely. The price is that some requests Azure will
refuse are sent to it, such as a continuation whose remembered context is too long. Azure
then answers with its own error.

The TPM refusal needs a configured limit. One learned from headers is used for
the clamp, but the first report may already be a temporary reduction, and a
refusal would make that permanent for the request. The refusal's diagnostics
include the bound it compared.

The codes are sent as `error.code`. LiteLLM would put the HTTP status there, so
the proxy raises LiteLLM's own error type with the code filled in, and keeps the
details under `error.provider_specific_fields`. Errors from Azure keep the
envelope LiteLLM gives them.

### Queue and fairness

Each deployment has a bounded queue (default 64 waiters) served by a single
timer. When capacity is short, one waiter is selected as the head and keeps
that position until it is admitted or leaves. A flow is the request's
`prompt_cache_key` when present; requests without one share a single flow.
Within a flow, requests keep their order of arrival whatever they cost. Between
flows, the head is the request with the smallest key: its flow's usage in the
last minute plus its own cost, as in weighted fair queueing, less a minute's
share of the TPM for every second it has waited, counted from its first attempt
so that a retry keeps it. Without a TPM limit the queue is first come, first
served.

Every waiter ages at the same rate, so the key is a virtual start tag: a
request that arrives more than `(usage + cost) / (TPM / 60)` seconds after
another ranks behind it, which is at most about two minutes because neither term
exceeds the TPM. Without aging, a large request could wait forever behind a
steady stream of small ones whose usage kept leaving the window. Aging bounds
which later arrivals can overtake a request. It does not bound the wait itself:
six requests that each need the whole TPM start a minute apart, however fair the
order, and those that cannot start within the wait limit are refused.

Other waiters may start before the head (backfilling), also ahead of older ones
of their own flow that do not fit yet. This is the deliberate exception to the
order above, and it must not delay the head. When the head can start depends on
when the running requests settle and how much output they report, which is not
known. The scheduler reasons about three cases: they report no output, up to
their likely output (the 90th percentile observed, or the configured prior), or
use their whole reservation. Usage only falls until the next grant, so the head
starts by a given time exactly if it fits at that time. A waiter may go first
only if the head still

- fits beside it at the start it has if nothing settles, and at the start it has
  if outputs are as likely, when those are before its deadline; and
- is delayed by it, together with everything let past the head before, in at
  most a tenth of the likely settlements, both at the head's earliest possible
  start and at its deadline.

The second condition covers outputs below the likely one, which free capacity for the head
sooner. Without it, a small request could take the last room from a head that a small
settlement would have started in time. Requiring zero risk instead would stop all backfill
whenever the head's start depends on a settlement. A head that misses its deadline even if
running requests produce no output is doomed and is not protected, since holding capacity
for it would waste it.

Each pass of the scheduler first removes the waiters whose wait is already over:
a timer or the event loop can be late, and overdue work is never sent. It then
grants what fits, removes the waiters whose wait ends at this very moment, and
grants again, because an expired head may have held others back. A request whose
wait ends at the moment it fits therefore starts. If the loop stalls between a
grant and the request resuming, the deadline is checked once more and the
reservation returned. A zero wait means now or not at all: the first attempt is
admitted if it fits, and there is no second one.

A refused request receives HTTP 429 with `Retry-After` and `retry-after-ms`. The
hint is the time until the request alone would fit, whatever holds it back:
tokens, requests, a cooldown or Azure's reset. It also allows for the work queued
ahead, but not beyond the last of those deadlines, by when every one of them has
left. Cancelled waiters leave the queue at once.

### Retries

For a managed Responses or Chat request, the controller is the
only layer that resends to Azure. Every send it makes was admitted and is
counted. The pinned LiteLLM has these resend layers; the last column says how
each is controlled, or that it is not:

| Layer | What decides it | Control |
| --- | --- | --- |
| Router retry of a complete result | Budget: the request's `num_retries`, else the route's, else the router's (both pinned to 0); a `retry_policy` field replaces the budget for its error class, unless the request sets `num_retries: 0` | Each generated route has `num_retries: 0`; `router_settings.num_retries: 0`; `retry_policy` zero for rate limits, 503 and the default; the controller sets the request's `num_retries` to 0 |
| Router retry of a stream failing before content, which can run after `dispatch` returned the stream | The same budget (`stream_policy`) | The same controls |
| Request-selected retries and fallbacks | Request keys `fallbacks`, `context_window_fallbacks`, `content_policy_fallbacks`, `model_group_retry_policy`, `max_retries`, the header `x-litellm-num-retries`, and the same settings inside `router_settings_override`, which LiteLLM also fills from a key's or team's router settings | `backoff.own_retries` removes them, and only them, from the override (its other settings stay), sets `disable_fallbacks`, and counts `client_retry_controls_removed`; it runs for every Responses or Chat request on the managed route types, admitted or not (`client_retry_controls_removed_unadmitted`); startup rejects policy files that configure fallbacks or retries |
| Comma-separated `model` on Chat | `route_request` sends an `acompletion` whose model contains a comma to every listed deployment (`abatch_completion`, `abatch_completion_fastest_response`) around the wrapper's admission | Refused with 400 `unsupported_model_list` before anything is sent; counted as `rejected_unsupported_model_list` in the status' top-level `counters` |
| OpenAI client | `max_retries` | The router's own default is 0; the request key is removed |
| Same-origin redirect (307) | The HTTP client follows redirects; there is no per-route switch | **Not controlled.** A redirect answers instead of processing the request, so the second send is its first accepted one, but it can cost an extra request against RPM |
| Redirect to another origin | The same client would resend the request, and httpx drops only `Authorization`, so Azure's `api-key` would follow | **Credentials controlled, resend not.** `redirects` removes every credential header when the origin changes; the redirect still costs a request on the target and is not admitted |
| Any other HTTP route | LiteLLM also serves `/v1/messages`, realtime sessions, administration and hundreds more, around the wrapper's admission | Refused with 404 before LiteLLM sees it (`client_routes`) |
| WebSocket client | LiteLLM serves `/v1/responses`, realtime and other routes over WebSocket, around the wrapper's admission | Refused with 403 for every path before LiteLLM sees it (`websockets`) |
| WebSocket redirect | LiteLLM opens a WebSocket to Azure itself when an HTTP request starts a realtime or live session; the `websockets` library follows a redirect to any host with every header | Those routes are not served, and the redirect is not followed (`websockets`); the connection fails with the redirect's status |
| aiohttp "Session is closed" resend | Raised before any bytes are written | **Not controlled**, and not a duplicate |
| Owned client's connection failure | A connect error, before the request is written, makes a fresh client | **Not controlled**, and not a duplicate |

`disable_fallbacks` is a second barrier: the router
treats it as a routing key (`router_attempt.ROUTING_KEYS`), so the deployment call, and
Azure, never receive it, and a true value stops its fallback walk and its mid-stream replay
(`router_utils/fallback_event_handlers.fallbacks_disabled_for_request`). It is not set when
there is no router, because the request would then go straight to LiteLLM's client.

The three configuration controls each end the default retries alone. Only the
retry-policy field also stops a client's positive `num_retries`; the controller's
removal of request keys covers every other key, and the other layers cover the
routes that a request bypasses. Routes are the ones this proxy generates;
nothing else is in the router's model list. Changing the policy to give LiteLLM
a retry budget or a fallback is a startup error, because two owners would send
unadmitted requests.

Only rate-limit exceptions and 503 errors from dispatch go through
`response.decide_failure`. It chooses a typed action without waiting,
retrying or changing a reservation. Budget and iteration limits are final even
if the error also carries a local limiter marker. Router cooldowns and minute
limits come next: these attempts never reached Azure, so both charges are
released. Remaining rate-limit errors are treated as upstream throttles. A 503
is handled below. Every other failure (authentication, validation, 404, 5xx
other than a proven 503, timeouts, connection errors, cancellation, an error
inside a stream) is never resent; it settles like any failure.

A timeout or a dropped connection may have executed the request, and a 5xx may have produced
output. An operation whose outcome is unknown cannot be repeated safely, so the client sees
the first failure and decides.

The loop in `backoff` owns dispatch, cooldown, settlement and rethrow.
Cancellation and ordinary errors bypass that decision. Complete responses are
settled immediately; once a stream is handed off, its callbacks own settlement.

Upstream 429s are classified as TPM, RPM, reduced limit, backend capacity, or other. Three
headers carry a hint: `Retry-After` (seconds, or an HTTP date), `retry-after-ms` and
`x-ms-retry-after-ms` (milliseconds), in any case and with LiteLLM's `llm_provider-` prefix.
Azure's documentation names `retry-after-ms`; its client libraries also use the `x-ms-`
spelling, in the same unit. The longest valid hint wins, and a value that is not a whole
number (or a date, for `Retry-After`), or is longer than a week, counts as no hint, so it
neither hides another header nor the 429. When several copies of one name differ, all are
kept and the longest valid one wins. A server hint sets the shared cooldown; without a hint,
the cooldown is an exponential backoff with jitter (1 to 60 seconds) driven by consecutive
hint-less 429s on that deployment. 429s that arrive while their burst's cooldown is running
share one backoff step, so six requests in flight do not escalate it six times. The cooldown
is set before the throttled attempt is refunded, because the refund wakes the queue and must
not send other requests into the same throttle. A retried request keeps its age and its
arrival number, though not its position: another request may have become the head meanwhile.
Its cost is computed again, since the 429 may have revealed the limit. The controller stops
retrying at its deadline, after `max_retries` or when dispatch returns a stream. If the
controller runs out of wait budget after an upstream 429, the client gets Azure's last
error, with a retry time no shorter than Azure's or the proxy's own.

**Retry bound.** `max_retries` (0 to 100, default 5) limits the sends after the first one,
so a request makes six by default. Booleans, floats and strings are rejected. It is
independent of `max_wait_seconds` (180 by default): whichever limit comes first ends the request. A request keeps one counter for all
of its retryable failures, so changing from a router cooldown to an Azure 429, or from a 429
to a 503, does not start it over. A retry is counted when the request is actually sent
again, after it was admitted once more, never for a wait that ended in a refusal. Refusals
that never reached Azure (LiteLLM's router cooldown or minute limiter) use the same counter,
but are counted apart: `retries_unsent` released their reservation and request slot, while
`retries_azure` followed a 429 or 503 that Azure answered, of which `retries_503` counts the
503s. `retries` is the sum of the first two. With `max_retries: 0` the first send is
admitted and made as usual, and a throttle is returned without a replay.

When the bound is reached, the final failure is handled like any other: the
shared cooldown is set from it and its reservation settled, in that order. Only
then is its error raised, without another sleep or admission, and
`retries_exhausted` counts it. The failure hook gives the client the remaining
cooldown, which already contains the longest valid hint of that error (the
error's own hint if the cooldown has passed), in the two headers this proxy
writes. It removes every other retry header by name, in any case and with
LiteLLM's prefix, because a copy of Azure's hint would contradict the computed
delay. It adds no other header. If the client cancels during a
wait, the request leaves the queue, nothing is dispatched, and the cooldown stays for
others.

**503 before a stream.** A 503 is resent only on positive evidence that Azure rejected the
request before any stream existed. Four facts must hold: LiteLLM raised its 503 error from
`dispatch` itself, so no stream had been returned; LiteLLM recorded 503 as *the provider's
own* HTTP status (`exception_mapping_utils.provider_origin_status`, which it never sets for
a status it made up or mapped, such as a 529 reported as 503); the error is not a mid-stream
failure that LiteLLM re-labelled; and an `httpx.HTTPStatusError` for a 503 response is among
its causes. The fourth fact exists because an error event inside a 200 stream can also
produce a 503 error with the provider's-own-status record set. Only a real HTTP response
chains the client library's status error. A client that received no bytes does not prove a
rejection: a timeout, a dropped connection, a 500, 502 or 504, or an error after the first
event may all have executed. Anything else is settled and raised like any failure.

The three hints (`Retry-After`, `retry-after-ms`, `x-ms-retry-after-ms`) set the wait as for
a 429: the longest valid one, plus up to a second of jitter. Without a hint the wait is the
same bounded, jittered exponential backoff (1 to 60 seconds), one step per burst, reset by a
hinted rejection or a response. A 503 is a capacity signal for the deployment, so it sets
the shared cooldown: requests queued behind it must not be sent into an unavailable backend.
It is never classified as token or request exhaustion; it is counted as `upstream_503`, with
`retries_503` for the resends it caused. Azure answered, so the reservation's tokens return
and the request slot stays, as for a 429; whatever Azure counted shows in later responses'
headers. That Azure does not count the tokens of a rejected 503 is an assumption, the same
one made for a 429. The cooldown a 503's hint sets covers the whole deployment, so a long
hint holds every request queued behind it for as long as it says, up to a week: a longer hint counts as no hint at all. A request resends after a 503 at
most twice. Those resends belong to the same `max_retries`, and a sequence mixing 429s and
503s resets neither count. Every resend waits in the queue again within the original
deadline, so the request keeps its priority and others are not overtaken. At the last
failure there is no sleep: the client gets the 503 with its status and the computed retry
hints, which replace Azure's own, as for a 429.

A request for a name the router does not serve with exactly one deployment, or
whose lookup failed, passes through without admission and is not remembered:
LiteLLM rejects an unknown model itself, and the next request repeats a failed
lookup instead of running without limits for the life of the process. It still
loses its retry and fallback controls (`own_retries` runs before the pass-through),
because the router may serve it after a failed lookup, and the router's model
list holds only the generated managed routes.

If recording a 429 or 503 fails (for example the cooldown cannot be set), the
reservation is settled at once with its whole charge kept, as for any failure that
may have run, the failure is logged by name as `retry_bookkeeping_failed`, and the
client gets Azure's original error. The request is not resent.

### Settlement

A [callback](litellm-primer.md#7-callbacks-and-usage) has to find the attempt it reports on.
The call id cannot identify it, because the client may choose it and reuse it. Each
reservation therefore has its own random token, stored in the `model_call_details` that
LiteLLM hands to the callbacks and never sends to Azure. A callback with a token settles
that attempt or nothing, so repeated, late and foreign callbacks have no effect. The call id
is only a fallback for an attempt that could not be tagged, and only while no other live
request has used it. A 429 reported late, when its retry is already streaming, is recognized
by its exception.

Whether a result is a stream is decided by whether it can be read, not by whether
it has usage: a complete response may lack it. The proxy also records who
counted a stream's usage. The server entry point wraps LiteLLM's estimator,
which is handed the stream's own request data, so that it leaves a mark there.
That function is private to LiteLLM; the version is pinned, and the proxy does
not start without it.

| Outcome | Tokens | Request slot |
| --- | --- | --- |
| Success with Azure's usage | input from admission, output from the response | kept |
| Native Chat Completions stream with LiteLLM's own count | that count; the estimator does not learn | kept |
| Response or stream without usage, whatever LiteLLM filled in | whole reservation kept; the estimator does not learn | kept |
| Upstream 429 | refunded; Azure's headers carry its own count | kept |
| Upstream 503 proven to precede any stream | refunded | kept |
| Upstream 4xx other than 429 | reduced to the input reservation | kept |
| Timeout, connection or server error | whole reservation kept, Azure may still be generating | kept |
| Client cancelled while upstream may be working | kept until usage arrives or the lease ends | kept |
| Client disconnected mid-stream | kept at the larger of the reservation and LiteLLM's partial count | kept |
| Cancelled before dispatch | refunded | refunded |

An error that never reached Azure cannot be told apart reliably from one that
did, so it is charged like a timeout. That overstates usage for one window,
which is the safe direction.

### Response outcomes

Observation only: the proxy names what each response was and changes nothing in
it. A response is never replayed, buffered, rewritten or kept, a retry decision
never reads these labels, and the charge is whatever settlement says. The
labels are counted per deployment whether or not telemetry is on (`outcome_*`,
`failure_*` and `failed_after_output` in the status route's counters) and, with
telemetry on, written as `result`, `failure` and `partial_output` beside the
settlement's own `outcome` and `source`. Each logical request has one
`Observation`, which every attempt and every late or repeated callback shares:
only the first verdict recorded counts, so a request retried after a 429 reports
its final attempt only, and a cancelled request keeps `cancelled` when its usage
arrives later.

| Label | Derived from |
| --- | --- |
| `completed` | A normal ending (`status: completed`, finish reason `stop`) with usable output |
| `tool_call` | An item that asks the client to act (`function_call`, `custom_tool_call`, `local_shell_call`, `computer_call`, `apply_patch_call`, `mcp_approval_request`, a `tool_search_call` with `execution: client`, a `shell_call` outside a hosted container) or Chat `tool_calls` (a tool outranks text). Tools the server ran (`web_search_call`, `file_search_call`, `code_interpreter_call`, `image_generation_call`, `mcp_call`, `mcp_list_tools` and every `*_output` item) are output, not requests: with text they are `completed`, alone they are `completed` as well |
| `refused` | A `refusal` content part, a Chat `refusal` or, for a converted stream, `response.refusal.delta` events seen on the way |
| `truncated` | `incomplete_details.reason` or Chat `finish_reason` of `max_output_tokens`, `max_tokens` or `length` |
| `filtered` | the reason `content_filter`, or a content-filter error that arrives after output was relayed (the filter cut the completion short; it counts as `failed_after_output` too) |
| `incomplete_other` | `status: incomplete` for any other or no reason |
| `empty` | A definitive normal ending whose every choice holds nothing usable; reasoning alone and whitespace alone count as nothing |
| `failed` | A result with `status: failed`, an exception raised by dispatch, or the failure callback of a started stream |
| `disconnected` | LiteLLM's `ClientDisconnected` marker; not a failure |
| `cancelled` | The client cancelled before a response existed, or the Responses status `cancelled` |
| `unknown` | Anything else: a missing or unfinished result, an unlisted finish reason, no choices, a contradiction, a stream whose lease expired with no report, a redacted result that nothing relayed can decide |

`unknown` is never `empty`. A converted stream that ended with no output after
output events were relayed is a contradiction, so it is `unknown` as well.

A content-filter error is `blocked_prompt` only before any output: raised by
dispatch, or reported for a stream, with nothing relayed. After output (also the
first delta of a converted Chat stream, which LiteLLM reads inside dispatch) the
model had started, so the verdict is `filtered` with `failed_after_output`. A
stream's handover alone is no proof of output: LiteLLM may open the provider's
stream on first read and deliver a prompt rejection through it.

A stream that no callback ever ends gets `unknown` when its lease expires (`lease_expired`),
through the same once-only path, so a request that already has a result keeps it. LiteLLM
reports nothing when the client leaves before the first chunk, so such a request is
`unknown` after its lease, not `disconnected`.

Failures carry one class, taken from fields in this order: a stable code
(`code`, `type`, Azure's `innererror.code`, all lowercased and only if they look
like codes), then LiteLLM's exception class and the HTTP status, then the
causes behind the error (a timeout or a dropped connection from the HTTP
client). A mid-stream failure arrives wrapped in LiteLLM's
`MidStreamFallbackError`; the error it keeps as `original_exception` is what is
classified, so a mid-stream 429 is `throttled` and a dropped connection is
`connection`. The message is never read, because its wording changes and may hold the
prompt. The order of the rules is their registration order in
`mintweir/proxy/server/response.py`:

| Class | Fields |
| --- | --- |
| `blocked_prompt` | `content_filter`, `ResponsibleAIPolicyViolation`, `content_policy_violation`, `ContentPolicyViolationError` |
| `too_large` | `context_length_exceeded`, `string_above_max_length`, HTTP 413, `ContextWindowExceededError` |
| `unsupported_tools` | HTTP 400 or 422 whose `param` begins with `tools`, `tool_choice`, `functions`, `function_call` or `parallel_tool_calls` |
| `validation` | any other 400 or 422, `invalid_request_error`, `invalid_value` and similar codes |
| `auth` | 401, 403, `AuthenticationError`, `PermissionDeniedError`, `AccessDenied` |
| `not_found` | 404, `DeploymentNotFound`, `NotFoundError` |
| `conflict` | 409 |
| `throttled` | 429, `RateLimitError`, `RouterRateLimitError`, `rate_limit_exceeded` |
| `timeout` | 408, 504, `Timeout`, an HTTP client timeout in the causes |
| `connection` | a dropped or refused connection in the causes |
| `server` | the provider's own 5xx (LiteLLM keeps it as `litellm_provider_origin_status`, which it does not set for a status it made up) or `server_error` and similar codes |
| `adapter` | a 5xx class or status that LiteLLM raised itself with no provider answer behind it: a connection it could not set up, a conversion that broke, a mid-stream wrapper with nothing behind it, and, on native Chat, an error event inside a 200 stream (LiteLLM keeps neither its code nor a provider status) |
| `other` | everything else, such as Azure's plain `BadRequest` for an unsupported tool |

What LiteLLM passes on limits the labels:

- With `turn_off_message_logging` on, as in the shipped policy, LiteLLM replaces the text
  in the final object that a callback receives by a constant. The verdict then uses only
  the structure (`finish_reason` or `status`, item types and tool calls) and which kinds of
  output were relayed.
- LiteLLM's streaming hook sees only the final chunk of a native Chat stream, so the proxy
  also reads LiteLLM's own record of what was relayed. If that shows nothing, the result is `unknown` rather than `empty`, and a stream that fails after
  only a refusal is not counted as `failed_after_output`.
- `response.failed` and `error` events arrive as the same exception, so both are `failed`.
- A converted, non-streamed refusal reaches the client as an empty message, so it is
  reported as `empty`. The stream of the same refusal is `refused`.
- A converted, non-streamed Responses result with no output, or with status `failed`,
  becomes an HTTP 500 of LiteLLM and is reported as `failed` with class `server`.

A refusal beside text is `refused`, and text beside a tool call is `tool_call`. Provider
correlation identifiers (`apim-request-id`, `x-request-id`, `x-ms-request-id`) are not
recorded, but still reach the client as LiteLLM forwards them.

### Process model

The state lives in one process. The proxy starts LiteLLM with `--num_workers 1`.
The server entry point checks every occurrence of that option, because the last
one wins, and then asks LiteLLM's own parser what it would use.
Separate proxies sharing a deployment see each other only through Azure's
headers, as external traffic.

## Interpreting telemetry

[Local recording](rate-limiting.md#local-performance-telemetry) observes the existing
scheduler; it never changes the budget. Schema version 1 uses a process `run_id`,
a random `request_id` and a one-based dispatch `attempt` (zero before dispatch).
Retries share one completion. `admission_wait` and `budget_snapshot` are deployment
observations, not per-request events. The blocker describes the **cheapest** waiter;
`protection` means that it fits the budget but remained queued. Fairness deliberately
limits backfill. Local token headroom alone ignores cooldowns, request limits,
external usage, and stale observations. Neither measure proves Azure would accept
another request.

- The report reconstructs rolling TPM (tokens per minute) from Azure-reported usage only. It
  assigns input to dispatch and output to settlement. This is not Azure's counter.
  In-progress, lost, interrupted and estimated usage can leave gaps; completed streams can
  revise earlier input totals. The local 61-second series includes reservations. Cached
  input and reasoning are subsets, not extra tokens. Peak and budget series are separate per
  run and deployment.
- Snapshots follow scheduler passes and repeat every five seconds while busy. Queued
  utilization weights known usage divided by effective capacity by time until the next
  sample, capped at five seconds. Percentiles are sample-based. Excess reservation is
  positive reserved cost minus actual usage times seconds with concurrent queued demand,
  excluding requests outliving the charge window. Token-seconds measure pressure, not
  recoverable tokens.
- Durations use a monotonic clock. Counting includes worker wait; retry wait is part of
  queue time. The stream header time is dispatch to stream return, not wire latency. First
  content is measured from wrapper entry to a text or tool delta. Converted Chat can read
  ahead during dispatch, and native Chat exposes only its last chunk to this hook. Missing
  observations stay blank. Speed divides reported output (including reasoning) by
  first-to-last content time when distinct; it is not visible typing speed.
- `result`, `failure` and `partial_output` on a completed request name what the response
  was, a different fact from `outcome` (how the reservation ended) and `source` (who counted
  the usage). See [Response outcomes](#response-outcomes). Records without them are left out
  of that count, never read as unknown.
- `mintweir replay` compares recorded costs against an alternate input margin and output
  reserve multiplier. It uses successful single-attempt Azure records with configured
  limits, grouped by run, deployment and limits. Select `--run` or `--deployment` to narrow
  it. Both scenarios use the real guarded budget with default short windows, fixed arrivals
  and service times, one ordered queue, no deadlines, fairness, retries, external traffic or
  temporary reductions. Settlements over budget are a risk signal, not predicted rejections.
  Compare representative live runs before changing policy.

## Limitations

- Azure's enforcement algorithm is not published in detail; this is a model.
- A same-origin redirect and the HTTP client's connection recovery resend without a separate
  admission (see the table under [Retries](#retries)). Conversely, a Chat concurrency
  refusal inside the router can consume a local request slot and trigger Azure-style backoff
  without an upstream send.
- Failures other than a 429 or a proven 503 reach the client at once, even brief ones.
- The reserved output of a stream that outlives the window is charged at admission time; the
  reported output replaces it only when the stream ends.
- When another client stops, the proxy keeps assuming its usage until a newer response or a
  minute without one, and can underuse the deployment meanwhile.
- The headers of a non-streamed response are assumed to describe Azure's counter when the
  request arrived, as a stream's do.
- A request over the TPM budget is judged against the configured limit, not a temporarily
  reduced one, because the reduction may end while it waits. Such a request waits and, if
  the reduction outlasts the wait limit, receives a 429 whose diagnostics name
  `tpm_temporarily_reduced`.
- The context limit is known only when LiteLLM's model map knows the base model or the
  policy sets `context_tokens`; otherwise only Azure detects overflow.
- The 10% tolerance that refusals keep for a different tokenizer is an estimate, not a
  measured value.
- Usage above its reservation is only known when a response settles. The window can then
  exceed the TPM, and the next requests wait for it to drain.
- Backfill relies on the likely output of running requests, with every total up to it taken
  as equally likely. A request that produces more can still delay the head by the time its
  output takes to leave the window.
- No wait is guaranteed under an arbitrary backlog. A large request that became the head is
  not overtaken, but reaching the head takes as long as the work ranked before it.
- Counting a very large body still holds the interpreter lock for short moments, and a
  scheduling pass for a few milliseconds at thousands of requests per minute. Both delay
  every deployment, since they share one event loop.
