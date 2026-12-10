"""Recording-local evidence for mapped requests. Never infer the reset cause."""


class ExchangeObservations:
    """Look back from a check to the immediately active request, never across a cut."""
    def __init__(self, flows):
        self.routes = [(f, r) for f in flows for r in f['exchanges']]
        self.tags = {name for flow, route in self.routes for name in (flow['signal'], route['reply'])}

    def observe(self, frame, channel, end):
        return [dict(observation=flow['observation'], request=flow['signal'], reply=route['reply'],
                     reset_line=route['reset_line'], release_source_proven=False,
                     **_window(frame, channel, end, flow, route)) for flow, route in self.routes]


def _window(frame, channel, end, flow, route, limit=4096):
    request, reply = flow['signal'], route['reply']
    missing = [n for n in (request, reply) if n not in frame.columns]
    if missing:
        return dict(status='missing_channels', missing=missing)
    steps, req, ack = (frame.columns[k] for k in (channel, request, reply))
    active = not flow['required_level']
    polarity = route['reply_level']
    senders = {s['writer']['step'] for s in flow['requests']
               if s['writer']['controller'].casefold() == channel.casefold()}
    cuts = [frame.cuts, *(frame.signal_cuts.get(k, ()) for k in (channel, request, reply))]
    # Find both sides of the check and a low-to-high transition (or its
    # inverse) near an actual issuing step. A level at file start is censored.
    first = end - 1
    floor = max(0, end-limit)
    while first > floor and steps[first-1] == steps[end-1]:
        first -= 1
    if first <= floor:
        return dict(status='search_limit' if floor else 'partial_check')
    if req[first] != active:
        return dict(status='request_not_active_at_check' if req[first] in (0,1) else 'missing_sample')
    issued = first
    while issued > floor and req[issued-1] == active:
        issued -= 1
    if issued <= floor:
        return dict(status='search_limit' if floor else 'partial_request')
    positions = range(issued-1, end+1)
    if any(any(i in cut for cut in cuts) or frame.times[i] <= frame.times[i-1] for i in range(issued,end+1)):
        return dict(status='discontinuous')
    if any(frame.estimated[i] or steps[i] is None or req[i] not in (0,1) or ack[i] not in (0,1)
           for i in positions):
        return dict(status='missing_or_estimated_sample')
    if (not senders.intersection(steps[issued-1:issued+1]) or
            any(steps[i] == steps[first] for i in range(issued-1, first)) or
            any(steps[i] in senders and steps[i] != steps[i-1] for i in range(issued+1, first))):
        return dict(status='request_visit_uncertain')
    changes = [i for i in range(issued, end+1) if req[i] != req[i-1]]
    if len(changes) != 2:
        return dict(status='request_reasserted' if len(changes) > 2 else 'no_sampled_reset')
    reset = changes[1]
    event = dict(request_index=frame.indices[issued], reset_index=frame.indices[reset])
    if ack[issued-1] == polarity:
        return dict(status='preexisting_reply', **event)
    replies = [i for i in range(issued, reset+1) if ack[i] != ack[i-1]]
    if len(replies) != 1:
        return dict(status='multiple_reply_edges' if replies else 'no_reply_before_reset', **event)
    received, = replies
    return dict(status='sampled_sequence' if issued < received < reset else 'coincident_edges',
                reply_index=frame.indices[received], **event)


def peer_window(frame, channel, end, peer, destination):
    """A single observed peer step change inside this continuous local visit.

    No time threshold, interpolation, search in other recordings or inference
    of unobserved intermediate writes. This is evidence, not a branch vote.
    """
    info = dict(peer=peer, destination=destination, release_source_proven=False)
    if peer not in frame.columns:
        return dict(info, status='missing_peer')
    local, remote = frame.columns[channel], frame.columns[peer]
    first = end - 1
    while first > 0 and local[first-1] == local[first]:
        first -= 1
    if not first:
        return dict(info, status='partial_visit')
    cuts = (frame.cuts, frame.signal_cuts.get(channel, ()), frame.signal_cuts.get(peer, ()))
    for i in range(first-1, end+1):
        if local[i] is None or remote[i] is None or frame.estimated[i]:
            return dict(info, status='missing_or_estimated_sample')
        if i >= first and (any(i in gap for gap in cuts) or frame.times[i] <= frame.times[i-1]):
            return dict(info, status='sampling_gap')
    hits = [i for i in range(first, end+1) if remote[i] == destination and remote[i-1] != destination]
    if len(hits) != 1:
        return dict(info, status='multiple_peer_changes' if hits else 'no_peer_change')
    hit, = hits
    return dict(info, status='one_peer_change', start_index=frame.indices[first],
                peer_index=frame.indices[hit], observed_from=remote[hit-1],
                lead_ms=round(frame.times[end] - frame.times[hit], 6))
