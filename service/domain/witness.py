"""Survey-crew witness coverage and survey-fee payment orders.

A witness is a survey crew whose construction protection circle is active on
the queried day and reaches a boundary stake.  Multiple drawings delivered by
the same crew count as a single independent source for a stake.

A fee order splits a station budget into up-front cash paid to each crew and a
reserve.  The order guarantees every eligible crew group that, when jointly
claiming a stake, the group loses at most ``guarantee`` yuan: the reserve tops
up ``max(0, fee - guarantee - cash already held by the group)``.  The reserve
must survive the most expensive collection of pairwise disjoint simultaneous
claims, which is a weighted set-packing problem over the crew bitmask universe.
"""
import json

from ..codec import encode
from ..errors import ServiceError
from . import intake, projection

MAX_CREWS = 8
MAX_STAKES = 12
MAX_STAKE_FEE = 12
MAX_BUDGET = 48
MAX_COORD = 1000000

_VIEW_CACHE = {}
_VIEW_CACHE_LIMIT = 16


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS witness_crew(
        crew TEXT PRIMARY KEY, sequence INTEGER NOT NULL, recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS witness_stake(
        stake TEXT PRIMARY KEY, x INTEGER NOT NULL, y INTEGER NOT NULL,
        fee INTEGER NOT NULL, required_crews INTEGER NOT NULL,
        sequence INTEGER NOT NULL, recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS fee_order(
        "order" TEXT PRIMARY KEY, scope TEXT NOT NULL, day TEXT NOT NULL,
        generation INTEGER NOT NULL, budget INTEGER NOT NULL, guarantee INTEGER NOT NULL,
        cash_total INTEGER NOT NULL, reserve_initial INTEGER NOT NULL, reserve_remaining INTEGER NOT NULL,
        floors TEXT NOT NULL, eligibility TEXT NOT NULL, frontier TEXT NOT NULL,
        satisfied INTEGER NOT NULL, opened_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS fee_order_stake(
        "order" TEXT NOT NULL REFERENCES fee_order("order"), stake TEXT NOT NULL,
        fee INTEGER NOT NULL, required_crews INTEGER NOT NULL,
        PRIMARY KEY("order",stake)
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS fee_order_crew(
        "order" TEXT NOT NULL REFERENCES fee_order("order"), crew TEXT NOT NULL,
        sequence INTEGER NOT NULL, cash INTEGER NOT NULL, exited INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY("order",crew)
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS fee_claim(
        claim TEXT PRIMARY KEY, "order" TEXT NOT NULL REFERENCES fee_order("order"),
        stake TEXT NOT NULL, top_up INTEGER NOT NULL,
        recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS fee_claim_crew(
        claim TEXT NOT NULL REFERENCES fee_claim(claim), "order" TEXT NOT NULL,
        crew TEXT NOT NULL, prior_cash INTEGER NOT NULL,
        PRIMARY KEY(claim,crew)
    ) WITHOUT ROWID''')


# ---------------------------------------------------------------------------
# Registries: the roster of survey crews and the station's boundary stakes.
# ---------------------------------------------------------------------------

def _identifiers(values, field, limit):
    if not isinstance(values, list) or not 1 <= len(values) <= limit:
        raise ValueError(f'{field} must contain 1-{limit} identifiers')
    cleaned, seen = [], set()
    for value in values:
        name = intake.identifier(value, field.rstrip('s'))
        if name in seen:
            raise ValueError(f'duplicate {field.rstrip("s")}: {name}')
        seen.add(name)
        cleaned.append(name)
    return cleaned


def register_crews(db, data):
    crews = _identifiers(data.get('crews'), 'crews', MAX_CREWS)
    db.execute('DELETE FROM witness_crew')
    for sequence, crew in enumerate(crews, 1):
        db.execute('INSERT INTO witness_crew(crew,sequence) VALUES(?,?)', (crew, sequence))
    return {'crews': crews, 'count': len(crews)}


def register_stakes(db, data):
    raw = data.get('stakes')
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_STAKES:
        raise ValueError(f'stakes must contain 1-{MAX_STAKES} objects')
    cleaned, seen = [], set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError('each stake must be an object')
        stake = intake.identifier(item.get('stake'), 'stake')
        if stake in seen:
            raise ValueError(f'duplicate stake: {stake}')
        seen.add(stake)
        x = intake.integer(item.get('x'), 'x', -MAX_COORD, MAX_COORD)
        y = intake.integer(item.get('y'), 'y', -MAX_COORD, MAX_COORD)
        fee = intake.integer(item.get('fee'), 'fee', 0, MAX_STAKE_FEE)
        required = intake.integer(item.get('required_crews'), 'required_crews', 1, MAX_CREWS)
        cleaned.append((stake, x, y, fee, required))
    db.execute('DELETE FROM witness_stake')
    for sequence, (stake, x, y, fee, required) in enumerate(cleaned, 1):
        db.execute('INSERT INTO witness_stake VALUES(?,?,?,?,?,?,CURRENT_TIMESTAMP)',
                   (stake, x, y, fee, required, sequence))
    return {'stakes': [{'stake': stake, 'x': x, 'y': y, 'fee': fee, 'required_crews': required}
                       for stake, x, y, fee, required in cleaned], 'count': len(cleaned)}


def crew_roster(db, data):
    return {'crews': [row['crew'] for row in
                      db.execute('SELECT crew FROM witness_crew ORDER BY sequence').fetchall()]}


def stake_registry(db, data):
    return {'stakes': [dict(row) for row in
                       db.execute('SELECT stake,x,y,fee,required_crews FROM witness_stake ORDER BY sequence').fetchall()]}


# ---------------------------------------------------------------------------
# Coverage verification.
# ---------------------------------------------------------------------------

def _published_view(db, number, scope):
    file = db.execute('PRAGMA database_list').fetchone()['file'] or ''
    key = (file, number, scope)
    cached = _VIEW_CACHE.get(key)
    if cached is None:
        cached = projection.view(db, number, scope)
        if len(_VIEW_CACHE) >= _VIEW_CACHE_LIMIT:
            _VIEW_CACHE.pop(next(iter(_VIEW_CACHE)))
        _VIEW_CACHE[key] = cached
    return cached


def circle_reaches(circle, x, y):
    dx = circle['center'][0] - x
    dy = circle['center'][1] - y
    # A stake on the circle edge still counts: distance <= radius.
    return dx * dx + dy * dy <= circle['radius_cm'] ** 2


def check_coverage(db, data):
    scope = intake.identifier(data.get('scope'), 'scope')
    day = intake.calendar(data.get('day'), 'day').isoformat()
    number = projection.generation(db, data.get('generation'))
    circles = [row for row in _published_view(db, number, scope)
               if row.get('kind') == 'restriction' and row.get('crew')
               and row['from'] <= day < row['until']]
    registry = {row['stake']: dict(row) for row in db.execute('SELECT * FROM witness_stake').fetchall()}
    request = data.get('stakes')
    if request is None:
        targets = [registry[name] for name in sorted(registry)]
    else:
        names = _identifiers(request, 'stakes', MAX_STAKES)
        missing = next((name for name in names if name not in registry), None)
        if missing is not None:
            raise ServiceError(404, 'stake_missing', f'Unknown stake: {missing}')
        targets = [registry[name] for name in names]
    if not targets:
        raise ServiceError(409, 'no_stakes_registered', 'Register boundary stakes before coverage checks')
    results = []
    for target in targets:
        witnesses = {}
        for circle in circles:
            if circle_reaches(circle, target['x'], target['y']):
                witnesses.setdefault(circle['crew'], {'crew': circle['crew'], 'circles': []})
                witnesses[circle['crew']]['circles'].append(circle['id'])
        crews = sorted(witnesses)
        results.append({'stake': target['stake'], 'x': target['x'], 'y': target['y'],
                        'fee': target['fee'], 'required_crews': target['required_crews'],
                        'witness_count': len(crews), 'qualified': len(crews) >= target['required_crews'],
                        'witnesses': [witnesses[name] for name in crews]})
    return {'scope': scope, 'day': day, 'generation': number, 'stakes': results}


def coverage_matrix(db, scope, day, generation=None):
    """Return {stake: sorted crew names} using the active published drawings."""
    report = check_coverage(db, {'scope': scope, 'day': day, 'generation': generation})
    return {item['stake']: [w['crew'] for w in item['witnesses']] for item in report['stakes']}


# ---------------------------------------------------------------------------
# Fee-order optimization engine.
#
# Eligibility per stake: every crew subset of size >= required_crews drawn from
# the witnessing crews is an eligible group (crew bitmask).  Under guarantee g
# a group holding total cash h receives reserve top-up max(0, fee-g-h).  The
# reserve needed is the maximum total top-up of any collection of pairwise
# disjoint groups (weighted set packing on the bitmask universe).
# ---------------------------------------------------------------------------

def build_eligibility(crew_index, matrix, stake_rows):
    eligibility = []
    for row in stake_rows:
        names = sorted(matrix.get(row['stake'], ()))
        witness_mask = 0
        for name in names:
            if name in crew_index:
                witness_mask |= 1 << crew_index[name]
        groups = []
        sub = witness_mask
        while sub:
            if sub.bit_count() >= row['required_crews']:
                groups.append(sub)
            sub = (sub - 1) & witness_mask
        eligibility.append({'stake': row['stake'], 'fee': row['fee'],
                            'required_crews': row['required_crews'],
                            'witness_mask': witness_mask, 'groups': sorted(groups),
                            'witness_crews': names})
    return eligibility


def _stake_packing(stake, cash, guarantee, crew_count):
    """Best reserve from one stake over every used-crew mask.

    The same stake may be claimed by several pairwise disjoint groups, so the
    per-stake value of a crew subset is a weighted packing of its eligible
    groups (each group claims the stake once).
    """
    size = 1 << crew_count
    weighted = {}
    for mask in stake['groups']:
        held = 0
        bits = mask
        while bits:
            bit = bits & -bits
            held += cash[bit.bit_length() - 1]
            bits ^= bit
        top_up = stake['fee'] - guarantee - held
        if top_up > 0:
            weighted[mask] = top_up
    value = [0] * size
    chosen = [None] * size
    for mask in range(1, size):
        if not (mask & stake['witness_mask']) == mask:
            continue
        best_value, best_choice = 0, None
        sub = mask
        while sub:
            top_up = weighted.get(sub)
            if top_up is not None:
                rest = mask ^ sub
                candidate = top_up + value[rest]
                if candidate > best_value:
                    best_value, best_choice = candidate, (sub, rest)
            sub = (sub - 1) & mask
        value[mask], chosen[mask] = best_value, best_choice
    return value, chosen


def packing(crew_count, eligibility, cash, guarantee):
    """Worst-case reserve outlay and the disjoint claims producing it.

    Each stake can be claimed once per disjoint group, so the per-stake packing
    is folded into a global used-crew-mask DP across all stakes.
    """
    size = 1 << crew_count
    full = size - 1
    dp = [0] * size
    history = []
    for stake_index, stake in enumerate(eligibility):
        stake_value, stake_chosen = _stake_packing(stake, cash, guarantee, crew_count)
        new_dp = dp[:]
        links = {}
        for used in range(size):
            base = dp[used]
            available = full ^ used
            sub = available & stake['witness_mask']
            while True:
                added = stake_value[sub]
                if added:
                    target = used | sub
                    candidate = base + added
                    if candidate > new_dp[target]:
                        new_dp[target] = candidate
                        links[target] = (sub, used)
                if sub == 0:
                    break
                sub = (sub - 1) & available & stake['witness_mask']
        dp = new_dp
        history.append((stake_value, stake_chosen, links))
    endpoint = max(range(size), key=lambda mask: dp[mask])
    total, cursor, selection = dp[endpoint], endpoint, []
    for stake_index in range(len(eligibility) - 1, -1, -1):
        stake_value, stake_chosen, links = history[stake_index]
        link = links.get(cursor)
        if link is None:
            continue
        within, parent = link
        # Replay the per-stake groups that make up this stake's contribution.
        probe = within
        while probe:
            group_mask, rest = stake_chosen[probe]
            selection.append({'stake': eligibility[stake_index]['stake'],
                              'crew_mask': group_mask, 'fee': eligibility[stake_index]['fee'],
                              'top_up': weighted_top_up(eligibility[stake_index], group_mask,
                                                        cash, guarantee)})
            probe = rest
        cursor = parent
    selection.reverse()
    return total, selection


def weighted_top_up(stake, group_mask, cash, guarantee):
    held = 0
    bits = group_mask
    while bits:
        bit = bits & -bits
        held += cash[bit.bit_length() - 1]
        bits ^= bit
    return max(0, stake['fee'] - guarantee - held)


def _participation_order(crew_count, eligibility):
    scores = [0] * crew_count
    for stake in eligibility:
        bits = stake['witness_mask']
        while bits:
            bit = bits & -bits
            scores[bit.bit_length() - 1] += 1
            bits ^= bit
    return sorted(range(crew_count), key=lambda i: (-scores[i], i))


def _reserve_at(crew_count, eligibility, cash, guarantee):
    """Worst-case disjoint-claim reserve via subset DP."""
    size = 1 << crew_count
    dp = [0] * size
    for stake in eligibility:
        fee = stake['fee']
        weighted = {}
        for mask in stake['groups']:
            held = 0
            bits = mask
            while bits:
                bit = bits & -bits
                held += cash[bit.bit_length() - 1]
                bits ^= bit
            top_up = fee - guarantee - held
            if top_up > 0:
                weighted[mask] = top_up
        new_dp = dp[:]
        for used in range(size):
            base = dp[used]
            sub = stake['witness_mask']
            while sub:
                top_up = weighted.get(sub)
                if top_up is not None and not (used & sub):
                    target = used | sub
                    candidate = base + top_up
                    if candidate > new_dp[target]:
                        new_dp[target] = candidate
                sub = (sub - 1) & stake['witness_mask']
        dp = new_dp
    return max(dp)


class _ReserveCache:
    def __init__(self, crew_count, eligibility):
        self.n = crew_count
        self.eligibility = eligibility
        self.memo = {}

    def reserve(self, vector, guarantee):
        key = (tuple(vector), guarantee)
        value = self.memo.get(key)
        if value is None:
            value = _reserve_at(self.n, self.eligibility, tuple(vector), guarantee)
            self.memo[key] = value
        return value


def _minimum_vector(crew_count, eligibility, floors, guarantee, budget, cache):
    """Smallest feasible cash vector for one guarantee.

    The feasible region (cash + worst reserve <= budget) is downward closed, so
    a feasible vector can be reduced one yuan at a time to a minimum allocation.
    """
    order = _participation_order(crew_count, eligibility)

    def feasible(vector):
        total = sum(vector)
        return total <= budget and cache.reserve(vector, guarantee) <= budget - total

    vector = floors[:]
    if not feasible(vector):
        progressed = True
        while progressed and not feasible(vector):
            progressed = False
            for crew in order:
                if sum(vector) >= budget:
                    break
                if vector[crew] >= MAX_STAKE_FEE:
                    continue
                vector[crew] += 1
                progressed = True
                if feasible(vector):
                    break
        if not feasible(vector):
            return None

    changed = True
    while changed:
        changed = False
        for crew in order:
            while vector[crew] > floors[crew]:
                trial = vector[:]
                trial[crew] -= 1
                if feasible(trial):
                    vector = trial
                    changed = True
                else:
                    break
    return vector


def _grow_to_total(crew_count, eligibility, guarantee, base, total, budget, cache):
    """Grow a minimum vector to an exact total with backtracking.

    Downward closure guarantees a completion exists; depth-first search keeps
    memory bounded and the shared reserve cache makes each step cheap.
    """
    order = _participation_order(crew_count, eligibility)
    vector = base[:]

    def feasible(candidate):
        spent = sum(candidate)
        return spent <= budget and cache.reserve(candidate, guarantee) <= budget - spent

    def dive():
        spent = sum(vector)
        if spent == total:
            return feasible(vector)
        if spent > total:
            return False
        for crew in order:
            if vector[crew] >= MAX_STAKE_FEE:
                continue
            vector[crew] += 1
            if feasible(vector) and dive():
                return True
            vector[crew] -= 1
        return False

    return vector[:] if dive() else None


def build_frontier(crew_count, eligibility, floors, budget):
    floor_sum = sum(floors)
    if floor_sum > budget:
        raise ServiceError(422, 'floors_exceed_budget', 'Crew minimums already exceed the station budget')
    cache = _ReserveCache(crew_count, eligibility)
    minimums = {}
    for guarantee in range(0, MAX_STAKE_FEE + 1):
        vector = _minimum_vector(crew_count, eligibility, floors, guarantee, budget, cache)
        if vector is not None:
            minimums[guarantee] = vector
    if not minimums:
        raise ServiceError(409, 'fee_order_unfundable', 'No guarantee level fits the station budget')

    table = []
    for total in range(floor_sum, budget + 1):
        affordable = sorted(g for g, vector in minimums.items() if sum(vector) <= total)
        entry = None
        for guarantee in affordable:
            base = minimums[guarantee]
            if sum(base) == total:
                payments = base[:]
            else:
                payments = _grow_to_total(crew_count, eligibility, guarantee,
                                          base, total, budget, cache)
            if payments is not None:
                entry = {'cash_total': total, 'guarantee': guarantee,
                         'reserve': cache.reserve(payments, guarantee), 'payments': payments}
                break
        table.append(entry or {'cash_total': total, 'guarantee': None,
                               'reserve': None, 'payments': None})
    if all(row['guarantee'] is None for row in table):
        raise ServiceError(409, 'fee_order_unfundable', 'No cash arrangement fits the station budget')
    return table


def choose_order(table, cash_total, guarantee_cap, floor_sum, budget):
    """Select a non-dominated arrangement for the crew cash and guarantee asks."""
    feasible = [row for row in table if row['guarantee'] is not None]
    if cash_total is None and guarantee_cap is None:
        row = max(feasible, key=lambda item: item['cash_total'])
        return {'cash_total': row['cash_total'], 'guarantee': row['guarantee'],
                'payments': row['payments'][:], 'reserve': row['reserve'], 'satisfied': True}
    if cash_total is None:
        cash_total = floor_sum
    intake.integer(cash_total, 'cash_total', 0, budget)
    if guarantee_cap is None:
        guarantee_cap = MAX_STAKE_FEE
    intake.integer(guarantee_cap, 'guarantee_cap', 0, MAX_STAKE_FEE)
    row = next((item for item in table if item['cash_total'] == cash_total), None)
    if row is not None and row['guarantee'] is not None and row['guarantee'] <= guarantee_cap:
        return {'cash_total': cash_total, 'guarantee': row['guarantee'],
                'payments': row['payments'][:], 'reserve': row['reserve'], 'satisfied': True}
    within_cap = [item for item in feasible if item['guarantee'] <= guarantee_cap]
    if within_cap:
        picked = max(within_cap, key=lambda item: item['cash_total'])
        return {'cash_total': picked['cash_total'], 'guarantee': picked['guarantee'],
                'payments': picked['payments'][:], 'reserve': picked['reserve'], 'satisfied': False}
    picked = min(feasible, key=lambda item: item['guarantee'])
    return {'cash_total': cash_total, 'guarantee': picked['guarantee'],
            'payments': picked['payments'][:], 'reserve': picked['reserve'], 'satisfied': False}



# ---------------------------------------------------------------------------
# Fee order lifecycle: preview, open, joint claims, receipts, corrections.
# ---------------------------------------------------------------------------

def _load_order(db, order_id):
    row = db.execute('SELECT * FROM fee_order WHERE "order"=?', (order_id,)).fetchone()
    if row is None:
        raise ServiceError(404, 'fee_order_missing', 'Fee order was not found')
    return dict(row)


def _mask_names(mask, names):
    return [names[index] for index in range(len(names)) if mask & (1 << index)]


def _order_stakes(db, order_id):
    return [dict(row) for row in db.execute(
        'SELECT stake,fee,required_crews FROM fee_order_stake WHERE "order"=? ORDER BY stake', (order_id,)).fetchall()]


def _order_crews(db, order_id):
    return [dict(row) for row in db.execute(
        'SELECT crew,sequence,cash,exited FROM fee_order_crew WHERE "order"=? ORDER BY sequence', (order_id,)).fetchall()]


def _prepare_order(db, data):
    scope = intake.identifier(data.get('scope'), 'scope')
    day = intake.calendar(data.get('day'), 'day').isoformat()
    budget = intake.integer(data.get('budget'), 'budget', 0, MAX_BUDGET)
    crew_rows = db.execute('SELECT crew,sequence FROM witness_crew ORDER BY sequence').fetchall()
    if not crew_rows:
        raise ServiceError(409, 'no_crews_registered', 'Register survey crews before opening a fee order')
    names = [row['crew'] for row in crew_rows]
    index = {name: pos for pos, name in enumerate(names)}
    stake_rows = db.execute('SELECT stake,x,y,fee,required_crews FROM witness_stake ORDER BY sequence').fetchall()
    requested = data.get('stakes')
    if requested is not None:
        wanted = _identifiers(requested, 'stakes', MAX_STAKES)
        known = {row['stake'] for row in stake_rows}
        missing = next((name for name in wanted if name not in known), None)
        if missing is not None:
            raise ServiceError(404, 'stake_missing', f'Unknown stake: {missing}')
        stake_rows = [row for row in stake_rows if row['stake'] in wanted]
    if not stake_rows:
        raise ServiceError(409, 'no_stakes_registered', 'Register boundary stakes before opening a fee order')
    if sum(row['fee'] for row in stake_rows) > budget:
        raise ServiceError(422, 'budget_below_stake_face_value',
                           'The budget cannot cover the face value of the listed stakes')
    minimums = data.get('minimums', {})
    if not isinstance(minimums, dict):
        raise ValueError('minimums must map crew identifiers to nonnegative integers')
    floors = [0] * len(names)
    for crew, amount in minimums.items():
        name = intake.identifier(crew, 'crew')
        if name not in index:
            raise ServiceError(404, 'crew_missing', f'Unknown crew: {name}')
        floors[index[name]] = intake.integer(amount, 'minimum', 0, budget)
    matrix = coverage_matrix(db, scope, day, data.get('generation'))
    eligibility = build_eligibility(index, matrix, [dict(row) for row in stake_rows])
    unknown = sorted({crew for item in eligibility for crew in item['witness_crews'] if crew not in index})
    if unknown:
        raise ServiceError(409, 'unrostered_witness', f'Witness crew is not on the roster: {unknown[0]}')
    table = build_frontier(len(names), eligibility, floors, budget)
    chosen = choose_order(table, data.get('cash_total'), data.get('guarantee_cap'),
                          sum(floors), budget)
    return {'scope': scope, 'day': day, 'budget': budget, 'names': names, 'floors': floors,
            'stake_rows': [dict(row) for row in stake_rows], 'eligibility': eligibility,
            'table': table, 'chosen': chosen}


def _frontier_payload(table):
    return [{'cash_total': row['cash_total'],
             'guarantee': row['guarantee'],
             'reserve': row['reserve'],
             'payments': row['payments']} for row in table]


def preview_fee_order(db, data):
    prepared = _prepare_order(db, data)
    chosen = prepared['chosen']
    return {'scope': prepared['scope'], 'day': prepared['day'], 'budget': prepared['budget'],
            'crews': prepared['names'], 'floors': prepared['floors'],
            'cash_total': chosen['cash_total'], 'guarantee': chosen['guarantee'],
            'reserve_required': chosen['reserve'], 'payments': dict(zip(prepared['names'], chosen['payments'])),
            'both_requests_satisfied': chosen['satisfied'],
            'frontier': _frontier_payload(prepared['table']),
            'eligibility': _eligibility_payload(prepared['eligibility'], prepared['names'])}


def _eligibility_payload(eligibility, names):
    return [{'stake': item['stake'], 'fee': item['fee'], 'required_crews': item['required_crews'],
             'witness_crews': item['witness_crews'],
             'eligible_groups': [_mask_names(mask, names) for mask in item['groups']]}
            for item in eligibility]


def open_fee_order(db, data):
    order_id = intake.identifier(data.get('order'), 'order')
    if db.execute('SELECT 1 FROM fee_order WHERE "order"=?', (order_id,)).fetchone():
        raise ServiceError(409, 'fee_order_exists', 'This fee order identifier is already in use')
    prepared = _prepare_order(db, data)
    chosen = prepared['chosen']
    number = projection.generation(db, data.get('generation'))
    cash_total = chosen['cash_total']
    reserve_remaining = prepared['budget'] - cash_total
    db.execute('''INSERT INTO fee_order("order",scope,day,generation,budget,guarantee,cash_total,
        reserve_initial,reserve_remaining,floors,eligibility,frontier,satisfied)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
               (order_id, prepared['scope'], prepared['day'], number, prepared['budget'],
                chosen['guarantee'], cash_total, reserve_remaining, reserve_remaining,
                encode(prepared['floors']), encode(prepared['eligibility']),
                encode(prepared['table']), 1 if chosen['satisfied'] else 0))
    for pos, name in enumerate(prepared['names']):
        db.execute('INSERT INTO fee_order_crew("order",crew,sequence,cash) VALUES(?,?,?,?)',
                   (order_id, name, pos, chosen['payments'][pos]))
    for row in prepared['stake_rows']:
        db.execute('INSERT INTO fee_order_stake VALUES(?,?,?,?)',
                   (order_id, row['stake'], row['fee'], row['required_crews']))
    return _order_detail(db, order_id)


def _order_detail(db, order_id):
    order = _load_order(db, order_id)
    names = [row['crew'] for row in _order_crews(db, order_id)]
    eligibility = json.loads(order['eligibility'])
    return {'order': order_id, 'scope': order['scope'], 'day': order['day'],
            'generation': order['generation'], 'budget': order['budget'],
            'guarantee': order['guarantee'], 'cash_total': order['cash_total'],
            'reserve_initial': order['reserve_initial'], 'reserve_remaining': order['reserve_remaining'],
            'both_requests_satisfied': bool(order['satisfied']),
            'payments': {row['crew']: row['cash'] for row in _order_crews(db, order_id)},
            'exited_crews': [row['crew'] for row in _order_crews(db, order_id) if row['exited']],
            'frontier': _frontier_payload(json.loads(order['frontier'])),
            'eligibility': _eligibility_payload(eligibility, names),
            'claims': _claim_list(db, order_id)}


def _claim_list(db, order_id):
    rows = db.execute('SELECT claim,stake,top_up,recorded_at FROM fee_claim WHERE "order"=? ORDER BY claim',
                      (order_id,)).fetchall()
    claims = []
    for row in rows:
        members = db.execute('SELECT crew,prior_cash FROM fee_claim_crew WHERE claim=? ORDER BY crew',
                             (row['claim'],)).fetchall()
        claims.append({'claim': row['claim'], 'stake': row['stake'], 'top_up': row['top_up'],
                       'recorded_at': row['recorded_at'],
                       'crews': [{'crew': member['crew'], 'prior_cash': member['prior_cash']}
                                 for member in members]})
    return claims


def read_fee_order(db, data):
    return _order_detail(db, intake.identifier(data.get('order'), 'order'))


def claim_fee(db, data):
    order_id = intake.identifier(data.get('order'), 'order')
    claim_id = intake.identifier(data.get('claim'), 'claim')
    stake = intake.identifier(data.get('stake'), 'stake')
    order = _load_order(db, order_id)
    if db.execute('SELECT 1 FROM fee_claim WHERE claim=?', (claim_id,)).fetchone():
        raise ServiceError(409, 'claim_exists', 'This claim identifier is already in use')
    eligibility = json.loads(order['eligibility'])
    item = next((entry for entry in eligibility if entry['stake'] == stake), None)
    if item is None:
        raise ServiceError(404, 'stake_not_on_order', 'The stake is not part of this fee order')
    names = [row['crew'] for row in _order_crews(db, order_id)]
    index = {name: pos for pos, name in enumerate(names)}
    crews = _identifiers(data.get('crews'), 'crews', MAX_CREWS)
    crew_rows = {row['crew']: row for row in _order_crews(db, order_id)}
    unknown = next((name for name in crews if name not in index), None)
    if unknown is not None:
        raise ServiceError(404, 'crew_missing', f'Unknown crew: {unknown}')
    if any(crew_rows[name]['exited'] for name in crews):
        raise ServiceError(409, 'crew_exited', 'An exited crew cannot join further claims')
    mask = 0
    for name in crews:
        mask |= 1 << index[name]
    if mask not in item['groups']:
        raise ServiceError(409, 'group_not_qualified',
                           'These crews do not currently supply enough independent witnesses for the stake')
    held = sum(crew_rows[name]['cash'] for name in crews)
    top_up = max(0, item['fee'] - order['guarantee'] - held)
    if order['reserve_remaining'] < top_up:
        raise ServiceError(409, 'reserve_exhausted',
                           f'The reserve is {order["reserve_remaining"]} short of the {top_up} top-up')
    db.execute('INSERT INTO fee_claim(claim,"order",stake,top_up) VALUES(?,?,?,?)',
               (claim_id, order_id, stake, top_up))
    for name in crews:
        db.execute('INSERT INTO fee_claim_crew VALUES(?,?,?,?)',
                   (claim_id, order_id, name, crew_rows[name]['cash']))
    db.execute('UPDATE fee_order SET reserve_remaining=reserve_remaining-? WHERE "order"=?',
               (top_up, order_id))
    return {'claim': claim_id, 'order': order_id, 'stake': stake, 'crews': crews,
            'prior_cash': {name: crew_rows[name]['cash'] for name in crews},
            'top_up': top_up, 'guarantee': order['guarantee'],
            'reserve_remaining': order['reserve_remaining'] - top_up}


def claim_receipt(db, data):
    claim_id = intake.identifier(data.get('claim'), 'claim')
    row = db.execute('SELECT * FROM fee_claim WHERE claim=?', (claim_id,)).fetchone()
    if row is None:
        raise ServiceError(404, 'claim_missing', 'Claim receipt was not found')
    order = _load_order(db, row['order'])
    members = db.execute('SELECT crew,prior_cash FROM fee_claim_crew WHERE claim=? ORDER BY crew',
                         (claim_id,)).fetchall()
    return {'claim': claim_id, 'order': row['order'], 'stake': row['stake'],
            'top_up': row['top_up'], 'recorded_at': row['recorded_at'],
            'guarantee': order['guarantee'],
            'crews': [{'crew': member['crew'], 'prior_cash': member['prior_cash']} for member in members]}


def correct_fee_order(db, data):
    order_id = intake.identifier(data.get('order'), 'order')
    order = _load_order(db, order_id)
    extra = intake.integer(data.get('extra_funds', 0), 'extra_funds', 0, MAX_BUDGET)
    crew_rows = _order_crews(db, order_id)
    names = [row['crew'] for row in crew_rows]
    full_index = {row['crew']: row['sequence'] for row in crew_rows}
    claimed = {row['crew'] for row in
               db.execute('SELECT DISTINCT crew FROM fee_claim_crew WHERE "order"=?', (order_id,)).fetchall()}
    exited_mask = sum(1 << full_index[name] for name in claimed)
    active = [row for row in crew_rows if row['crew'] not in claimed]
    generation = projection.head(db)
    matrix = coverage_matrix(db, order['scope'], order['day'], generation)
    stakes = _order_stakes(db, order_id)
    # Eligibility keeps full-roster bit positions so stored masks stay valid for
    # later claims; groups containing an exited crew are filtered out.
    refreshed = build_eligibility(full_index, matrix, stakes)
    for item in refreshed:
        item['groups'] = [mask for mask in item['groups'] if not (mask & exited_mask)]
        item['witness_crews'] = [name for name in item['witness_crews'] if name not in claimed]
        item['witness_mask'] &= ~exited_mask
    active_cash = tuple(0 if row['crew'] in claimed else row['cash'] for row in crew_rows)
    needed, selection = packing(len(names), refreshed, active_cash, order['guarantee'])
    packing_detail = [{'stake': item['stake'], 'top_up': item['top_up'],
                       'crews': _mask_names(item['crew_mask'], names)} for item in selection]
    available = order['reserve_remaining'] + extra
    shortfall = max(0, needed - available)
    if shortfall > 0:
        return {'order': order_id, 'accepted': False, 'additional_funds_required': shortfall,
                'reserve_remaining': order['reserve_remaining'], 'reserve_required': needed,
                'funding_claims': packing_detail,
                'eligibility': _eligibility_payload(refreshed, names)}
    if claimed:
        placeholders = ','.join('?' for _ in claimed)
        db.execute(f'UPDATE fee_order_crew SET exited=1 WHERE "order"=? AND crew IN ({placeholders})',
                   (order_id, *sorted(claimed)))
    db.execute('''UPDATE fee_order SET eligibility=?, generation=?, reserve_remaining=?
        WHERE "order"=?''', (encode(refreshed), generation, available, order_id))
    return {'order': order_id, 'accepted': True, 'generation': generation,
            'additional_funds_required': 0, 'reserve_remaining': available,
            'reserve_required': needed, 'exited_crews': sorted(claimed),
            'funding_claims': packing_detail,
            'eligibility': _eligibility_payload(refreshed, names)}
