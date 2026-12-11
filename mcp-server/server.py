import json
import random
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceNotFoundError, ToolError
from mcp.server.mcpserver.utilities.types import Image
from mcp_types import ToolAnnotations
from pydantic import BaseModel, Field

import journal
from auth import AUTH0_ISSUER, LOCAL_USER, MCP_SERVER_URL, Auth0TokenVerifier

# The app's data and card art. The paths are relative to this file, not to wherever the server is started.
DATA_DIR = Path(__file__).parent.parent / 'tarot-app' / 'src' / 'data'
ART_DIR = Path(__file__).parent.parent / 'tarot-app' / 'public' / 'cards'


def load(name):
    return json.loads((DATA_DIR / f'{name}.json').read_text(encoding='utf-8'))


def by_id(items, id):
    """The item with this id, or None."""
    return next((item for item in items if item['id'] == id), None)


CARDS = load('cards')
SPREADS = load('spreads')
WAITE = load('waite')
SYMBOLS = load('symbols')

# Share of cards that come up reversed, matching the prototype.
REVERSAL_RATE = 0.25

# SystemRandom draws from the OS, like crypto.getRandomValues in the prototype.
rng = random.SystemRandom()

Suit = Literal['wands', 'cups', 'swords', 'pentacles']
# Read off the 1909 art for the main figure. Kept in step with Facing and Pose in types.ts.
Facing = Literal['left', 'right', 'forward', 'away']
Pose = Literal['standing', 'seated', 'walking', 'riding', 'kneeling', 'lying', 'falling', 'upside-down', 'dancing', 'flying']

# instructions are sent to the client when it connects. Claude's system prompt isn't ours, so the
# app's one rule has to travel with the server.
# Over HTTP, /mcp needs an Auth0 token, and AuthSettings tells clients where to log in. Over stdio
# (Claude Code starting this file) there is no login, so the auth settings don't apply.
mcp = MCPServer(
    name='tarot',
    instructions=(
        'Tarot here is for reflection, not fortune telling. A reading is a turn at the cards, not an answer. '
        "Talk about the cards and what the user wrote, ask questions, and never predict what will happen."
    ),
    token_verifier=Auth0TokenVerifier(),
    auth=AuthSettings(
        issuer_url=AUTH0_ISSUER,
        resource_server_url=MCP_SERVER_URL.geturl(),
        # Auth0TokenVerifier already checks the token was issued for this API.
        validate_token_resource=False,
    ),
)


def current_user():
    """Whose journal a tool uses: the logged-in caller over HTTP, LOCAL_USER over stdio."""
    token = get_access_token()
    return token.subject if token else LOCAL_USER


# The docstring and the Field description are the "menu" Claude reads.
# The function body is the "kitchen": Claude never sees it, only what it returns.
# structured_output=False: with "-> str" the SDK otherwise sends the result twice (content and structuredContent).
@mcp.tool(structured_output=False)
def get_card(
    id: Annotated[str, Field(description="The card's id, lowercase with hyphens, like 'moon' or 'seven-of-wands'")],
) -> str:
    """Look up one tarot card by id and return all its data: name, arcana, number or suit and rank, keywords upright and reversed, themes, reflection prompt, summary, meaning, advice, affirmation, as a person, the main figure's facing and pose, the symbols in the picture, and tappable details."""
    card = by_id(CARDS, id)
    if card is None:
        raise ToolError(f"No card with id '{id}'. Valid ids: {', '.join(c['id'] for c in CARDS)}")
    return json.dumps(card, indent=2)


# A tool result is a list of content blocks, not only text: here a line of text and the picture,
# which Claude looks at like any image. The app's own art, so both doors show the same card.
@mcp.tool(structured_output=False)
def show_card(
    id: Annotated[str, Field(description="The card's id, lowercase with hyphens, like 'moon' or 'two-of-cups'")],
) -> list:
    """Show one tarot card's picture: Pamela Colman Smith's 1909 art, upright as printed, with the card's name and the labeled details in it."""
    card = by_id(CARDS, id)
    if card is None:
        raise ToolError(f"No card with id '{id}'. Valid ids: {', '.join(c['id'] for c in CARDS)}")
    details = ', '.join(d['label'] for d in card['details'])
    return [f"{card['name']}. Details in the picture: {details}.", Image(path=ART_DIR / f'{id}.webp')]


# The set work is done here, so Claude gets what the cards share, not two full cards to diff by eye.
@mcp.tool(structured_output=False)
def compare_cards(
    ids: Annotated[list[str], Field(min_length=2, max_length=4, description="Two to four card ids, like ['moon', 'star']")],
) -> str:
    """Compare two to four tarot cards: the symbols, themes and upright keywords they share, then for each card its arcana or suit, the main figure's facing and pose, and the symbols only it has."""
    unknown = [i for i in ids if by_id(CARDS, i) is None]
    if unknown:
        raise ToolError(f"No card with id {', '.join(repr(u) for u in unknown)}. Valid ids: {', '.join(c['id'] for c in CARDS)}")
    cards = [by_id(CARDS, i) for i in ids]
    symbol_name = lambda s: by_id(SYMBOLS, s)['name']
    shared_symbols = set.intersection(*(set(c['symbols']) for c in cards))
    return json.dumps({
        'shared': {
            'symbols': sorted(symbol_name(s) for s in shared_symbols),
            'themes': sorted(set.intersection(*(set(c['themes']) for c in cards))),
            'upright_keywords': sorted(set.intersection(*(set(c['keywords']['upright']) for c in cards))),
        },
        'cards': [
            {
                'id': c['id'],
                'name': c['name'],
                'suit': c.get('suit', 'major arcana'),
                'facing': c['facing'],
                'pose': c['pose'],
                'only_here': sorted(symbol_name(s) for s in set(c['symbols']) - shared_symbols),
            }
            for c in cards
        ],
    }, indent=2)


WAITE_PARTS = {'description': 'picture', 'upright': 'upright', 'reversed': 'reversed'}


# The book is a resource, which only the person can attach. This tool lets Claude quote it, and the
# server picks out the sentences instead of handing Claude 78 cards of Waite to scan.
@mcp.tool(structured_output=False)
def search_waite(
    word: Annotated[str, Field(min_length=3, description="A word or phrase to look for, like 'cloud' or 'pillar'. It also matches inside longer words: 'cloud' finds 'clouds' and 'clouded'")],
) -> str:
    """Search A.E. Waite's The Pictorial Key to the Tarot (1911) for a word. Returns each card where it appears with only the sentences that contain it, and whether each is from his description of the picture or his upright or reversed meaning."""
    matches = []
    for text in WAITE['cards']:
        for part, label in WAITE_PARTS.items():
            sentences = [s for s in re.split(r'(?<=[.?!])\s+', text[part] or '') if word.lower() in s.lower()]
            if sentences:
                matches.append({'card_id': text['id'], 'card': by_id(CARDS, text['id'])['name'], 'part': label, 'sentences': sentences})
    return json.dumps({'word': word, 'matches': matches}, indent=2)


# The filtering happens here, not in the model: Claude gets the matching cards, not all of them to scan.
@mcp.tool(structured_output=False)
def find_cards(
    symbol: Annotated[str | None, Field(description="A symbol id from the card pictures, like 'pillars', 'dog' or 'water'")] = None,
    suit: Annotated[Suit | None, Field(description='A Minor suit')] = None,
    rank: Annotated[int | None, Field(description='A Minor card rank: 1 Ace to 10, then 11 Page, 12 Knight, 13 Queen, 14 King. Majors have no rank.', ge=1, le=14)] = None,
    facing: Annotated[Facing | None, Field(description="Where the main figure looks, from the viewer's side. away: the figure's back is turned")] = None,
    pose: Annotated[Pose | None, Field(description="What the main figure's body is doing")] = None,
) -> str:
    """Find cards by what is in the picture, by suit, by number, or by the main figure's facing and pose. Filters combine. Returns each matching card's id and name, and the symbol's summary and across line when filtering by symbol."""
    if all(v is None for v in (symbol, suit, rank, facing, pose)):
        raise ToolError('Give at least one of symbol, suit, rank, facing or pose.')
    found = {}
    if symbol is not None:
        found['symbol'] = by_id(SYMBOLS, symbol)
        if found['symbol'] is None:
            raise ToolError(f"No symbol '{symbol}'. Valid symbols: {', '.join(s['id'] for s in SYMBOLS)}")

    found['cards'] = [
        {'id': c['id'], 'name': c['name']}
        for c in CARDS
        if (symbol is None or symbol in c['symbols'])
        and (suit is None or c.get('suit') == suit)
        and (rank is None or c.get('rank') == rank)
        and (facing is None or c['facing'] == facing)
        and (pose is None or c['pose'] == pose)
    ]
    return json.dumps(found, indent=2)


@mcp.tool(structured_output=False)
def list_spreads() -> str:
    """List the tarot spreads: id, name, a one-line summary, and the positions in order."""
    return json.dumps([
        {'id': s['id'], 'name': s['name'], 'summary': s['summary'], 'positions': [p['name'] for p in s['positions']]}
        for s in SPREADS
    ], indent=2)


# The code draws the cards, never the model: Claude asks for a draw and reads what came up.
@mcp.tool(structured_output=False)
def draw_cards(
    spread_id: Annotated[str, Field(description="The spread's id from list_spreads, like 'past-present-future'")],
) -> str:
    """Shuffle and draw one card for each position in a spread. Returns each position with its question, the card, whether it is reversed, and the keywords for that orientation."""
    spread = by_id(SPREADS, spread_id)
    if spread is None:
        raise ToolError(f"No spread with id '{spread_id}'. Valid ids: {', '.join(s['id'] for s in SPREADS)}")

    positions = spread['positions']
    # sample deals from the deck: no card comes up twice.
    cards = rng.sample(CARDS, len(positions))

    draws = []
    for position, card in zip(positions, cards):
        reversed_ = rng.random() < REVERSAL_RATE
        draws.append({
            'position': position['name'],
            'question': position['prompt'],
            'card_id': card['id'],
            'card': card['name'],
            'reversed': reversed_,
            'keywords': card['keywords']['reversed' if reversed_ else 'upright'],
        })
    return json.dumps(draws, indent=2)


class DrawnCard(BaseModel):
    card_id: str = Field(description="The card's id, like 'moon'")
    reversed: bool = False


@mcp.tool(structured_output=False)
def get_readings(
    card_id: Annotated[str | None, Field(description="Only readings with this card, like 'moon'")] = None,
    spread_id: Annotated[str | None, Field(description="Only readings with this spread, like 'single'")] = None,
    since: Annotated[date | None, Field(description='Only readings on or after this day (UTC)')] = None,
    until: Annotated[date | None, Field(description='Only readings on or before this day (UTC)')] = None,
) -> str:
    """The user's saved readings from their journal, newest first: when, the spread, each card with its position and whether it was reversed, and the reflection the user wrote. A reading is a turn at the cards, not an answer; the reflections are the user's own words. Filters combine."""
    return readings_for(current_user(), card_id, spread_id, since, until)


# The tools' work, for an explicit user. The REST endpoints call these with the token's user.
def readings_for(user, card_id=None, spread_id=None, since=None, until=None):
    if card_id is not None and by_id(CARDS, card_id) is None:
        raise ToolError(f"No card with id '{card_id}'. Valid ids: {', '.join(c['id'] for c in CARDS)}")
    if spread_id is not None and by_id(SPREADS, spread_id) is None:
        raise ToolError(f"No spread with id '{spread_id}'. Valid ids: {', '.join(s['id'] for s in SPREADS)}")

    readings = [
        r for r in journal.all_readings(user)
        if (card_id is None or any(c['card_id'] == card_id for c in r['cards']))
        and (spread_id is None or r['spread_id'] == spread_id)
        and (since is None or r['created_at'][:10] >= since.isoformat())
        and (until is None or r['created_at'][:10] <= until.isoformat())
    ]
    add_names(readings)
    return json.dumps(readings, indent=2)


def add_names(readings):
    """Names alongside the ids, so Claude can talk about a reading without a get_card call per card."""
    for r in readings:
        positions = by_id(SPREADS, r['spread_id'])['positions']
        for c in r['cards']:
            c['position_name'] = positions[c['position']]['name']
            c['card'] = by_id(CARDS, c['card_id'])['name']


@mcp.tool(structured_output=False)
def save_reading(
    spread_id: Annotated[str, Field(description="The spread's id from list_spreads, like 'single'")],
    cards: Annotated[list[DrawnCard], Field(description="One card per position, in the spread's order")],
    reflection: Annotated[str, Field(description="The user's reflection, in their own words. Empty if they wrote none.")] = '',
) -> str:
    """Save a reading to the user's journal, where the app shows it too. For cards the user drew anywhere: in the app, with draw_cards, or from a physical deck. Returns the new reading's id."""
    return save_for(current_user(), spread_id, cards, reflection)


def save_for(user, spread_id, cards, reflection=''):
    spread = by_id(SPREADS, spread_id)
    if spread is None:
        raise ToolError(f"No spread with id '{spread_id}'. Valid ids: {', '.join(s['id'] for s in SPREADS)}")
    positions = spread['positions']
    if len(cards) != len(positions):
        raise ToolError(f"'{spread_id}' has {len(positions)} positions ({', '.join(p['name'] for p in positions)}), so it needs {len(positions)} cards, not {len(cards)}.")
    unknown = [c.card_id for c in cards if by_id(CARDS, c.card_id) is None]
    if unknown:
        raise ToolError(f"No card with id {', '.join(repr(u) for u in unknown)}. Valid ids: {', '.join(c['id'] for c in CARDS)}")

    id = journal.add_reading(user, spread_id, [(p['id'], c.card_id, c.reversed) for p, c in zip(positions, cards)], reflection)
    return json.dumps({'id': id})


# The same edit as the app's "Save changes", through the other door. The annotations tell the client
# it overwrites (destructive), and that sending the same text twice changes nothing more (idempotent).
@mcp.tool(structured_output=False, annotations=ToolAnnotations(destructive_hint=True, idempotent_hint=True))
def edit_reflection(
    reading_id: Annotated[str, Field(description="The reading's id, from get_readings")],
    reflection: Annotated[str, Field(description="The whole new reflection, in the user's own words. It replaces the old one.")],
) -> str:
    """Replace the reflection on one of the user's saved readings. The app shows the new text."""
    if not journal.set_reflection(current_user(), reading_id, reflection):
        raise ToolError(f"No reading with id '{reading_id}' in this journal. get_readings lists the ids.")
    return json.dumps({'id': reading_id, 'saved': True})


class ReflectionEdit(BaseModel):
    reading_id: str = Field(description="The reading's id, from get_readings")
    current: str = Field(description="The reflection exactly as get_readings showed it, or '' if the reading had none. If it has changed since, nothing is saved.")
    reflection: str = Field(description="The whole new reflection, in the user's own words. It replaces the old one. '' removes the reflection.")


# The bulk version of edit_reflection, with two safety catches edit_reflection doesn't have:
# - all or nothing: one transaction, so a failure never leaves half the edits saved.
# - current: each edit says what it expects to replace, so a change made in the app after
#   get_readings is never silently overwritten.
# dry_run is the approval step: Claude shows the before and after, the user says yes, Claude sends
# the same edits again without it. Not idempotent: once saved, the same edits fail their check.
@mcp.tool(structured_output=False, annotations=ToolAnnotations(destructive_hint=True))
def bulk_edit_reflections(
    edits: Annotated[list[ReflectionEdit], Field(min_length=1, max_length=100, description='One edit per reading, each reading once')],
    dry_run: Annotated[bool, Field(description='Check every edit and return each before and after, saving nothing. Show the user that list and wait for their yes before sending the same edits without dry_run.')] = False,
) -> str:
    """Replace the reflections on several saved readings at once, all or nothing: if any reading is missing or its reflection has changed since get_readings, nothing is saved and the error says which. Edits that would not change the text are left alone. Run it with dry_run first and get the user's approval."""
    return bulk_edit_for(current_user(), edits, dry_run)


def bulk_edit_for(user, edits, dry_run=False):
    ids = [e.reading_id for e in edits]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise ToolError(f"Each reading can be edited once per call. More than once: {', '.join(duplicates)}")

    problems, changes = journal.set_reflections(user, [(e.reading_id, e.current, e.reflection) for e in edits], dry_run)
    if problems:
        lines = '\n'.join(f'- {reading_id}: {reason}' for reading_id, reason in problems)
        raise ToolError(f'Nothing was saved. Fix these and try again, after get_readings if a reflection changed:\n{lines}')

    changed_ids = [reading_id for reading_id, _, _ in changes]
    unchanged_ids = [i for i in ids if i not in changed_ids]
    if dry_run:
        return json.dumps({
            'dry_run': True,
            'saved': False,
            'changes': [{'reading_id': reading_id, 'before': before, 'after': after} for reading_id, before, after in changes],
            'unchanged': unchanged_ids,
        }, indent=2)
    return json.dumps({'saved': True, 'changed': changed_ids, 'unchanged': unchanged_ids}, indent=2)


# The same shape as bulk_edit_reflections: dry_run shows what would go, the user approves, then one
# transaction deletes them all or none. The dry run returns the whole readings, not just ids, so the
# user approves what they can read: the date, the cards and what they wrote.
@mcp.tool(structured_output=False, annotations=ToolAnnotations(destructive_hint=True))
def delete_readings(
    reading_ids: Annotated[list[str], Field(min_length=1, max_length=100, description='The ids of the readings to delete, from get_readings, each once')],
    dry_run: Annotated[bool, Field(description='Check every id and return the readings that would be deleted, deleting nothing. Show the user that list and wait for their yes before sending the same ids without dry_run.')] = False,
) -> str:
    """Delete several saved readings from the user's journal, with their cards and reflections, all or nothing: if any id is not one of the user's readings, nothing is deleted and the error says which. This can't be undone. Run it with dry_run first and get the user's approval."""
    return delete_for(current_user(), reading_ids, dry_run)


def delete_for(user, reading_ids, dry_run=False):
    duplicates = sorted({i for i in reading_ids if reading_ids.count(i) > 1})
    if duplicates:
        raise ToolError(f"Each reading can be deleted once per call. More than once: {', '.join(duplicates)}")

    missing = journal.delete_readings(user, reading_ids, dry_run)
    if missing:
        raise ToolError(f"Nothing was deleted. No reading with these ids in this journal: {', '.join(missing)}")

    if dry_run:
        readings = [r for r in journal.all_readings(user) if r['id'] in reading_ids]
        add_names(readings)
        return json.dumps({'dry_run': True, 'deleted': False, 'readings': readings}, indent=2)
    return json.dumps({'deleted': reading_ids}, indent=2)


# A resource is reading material the person (or app) attaches. Claude reads it; nothing runs.
# {id} makes this a template: one resource per card, read by URI like tarot://waite/moon.
@mcp.resource('tarot://waite/{id}', mime_type='text/plain')
def waite(id: str) -> str:
    """A.E. Waite's own words on one card, from The Pictorial Key to the Tarot (1911): what the picture shows, then the upright and reversed meanings."""
    card = by_id(WAITE['cards'], id)
    if card is None:
        # Unlike a tool error, this goes to the app as a protocol error, not to Claude.
        raise ResourceNotFoundError(f"No Waite text for '{id}'")
    source = WAITE['source']
    reversed_ = f"Reversed: {card['reversed']}\n\n" if card['reversed'] else ''  # none for the Two of Cups
    return (
        f"{card['description']}\n\n"
        f"Upright: {card['upright']}\n\n"
        f"{reversed_}"
        f"Source: {source['author']}, {source['title']} ({source['edition']}), via {source['from']}. "
        f"{source['urls']['minors_and_meanings']}"
    )


# A prompt is a set menu the person picks. It can do what a tool can't: tell Claude to wait.
@mcp.prompt()
def daily_draw(
    question: Annotated[str, Field(description='What you are asking today. Leave blank for an open draw.')] = '',
) -> str:
    """A one-card daily draw: your first impression comes before any meaning."""
    asking = f'My question today: {question}' if question else 'I have no question today, just an open draw.'
    return f"""Let's do a daily one-card draw. {asking}

1. Call draw_cards with spread_id 'single'.
2. Tell me only the card's name and whether it is reversed. Then ask what I notice first, before any meaning.
3. Wait for my answer. Don't share keywords or meanings until I have written my first impression.
4. Then talk about the card, starting from what I wrote. Ask questions; don't predict what will happen."""


# A prompt can carry data as well as instructions: the week's readings go in with the request.
@mcp.prompt()
def weekly_review(
    days: Annotated[int, Field(ge=1, le=90, description='How many days back to look. 7 if blank.')] = 7,
) -> str:
    """Look back over your recent readings for patterns, as questions to you, not answers."""
    readings = readings_for(current_user(), since=date.today() - timedelta(days=days))
    return f"""Here are my tarot readings from the last {days} days, with what I wrote:

{readings}

Look back over them with me.
1. If there are none, say so and stop.
2. Point out patterns: cards or suits that keep coming up, reversals, and words or people that recur in what I wrote.
3. Call show_card for the card that came up most, and ask what I notice in it now.
4. Ask me two or three questions about the patterns. Don't predict what will happen, and don't tell me what they mean."""


if __name__ == '__main__':
    # stdio: stdout is the channel to the client, so never print() here.
    mcp.run()
