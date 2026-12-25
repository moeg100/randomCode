import curses
import random
import time
from curses import wrapper

# Minimum safe terminal dimensions so borders, snake, and UI text never clip or crash.
MIN_H, MIN_W = 12, 38

# FIX: Add WASD controls alongside arrow keys and map opposite directions cleanly.
# WHY: Improves ergonomics on laptops with small arrow keys and simplifies 180-degree turn checks.
KEY_MAP = {
    curses.KEY_UP: curses.KEY_UP,
    ord('w'): curses.KEY_UP,
    ord('W'): curses.KEY_UP,
    curses.KEY_DOWN: curses.KEY_DOWN,
    ord('s'): curses.KEY_DOWN,
    ord('S'): curses.KEY_DOWN,
    curses.KEY_LEFT: curses.KEY_LEFT,
    ord('a'): curses.KEY_LEFT,
    ord('A'): curses.KEY_LEFT,
    curses.KEY_RIGHT: curses.KEY_RIGHT,
    ord('d'): curses.KEY_RIGHT,
    ord('D'): curses.KEY_RIGHT,
}

OPPOSITE = {
    curses.KEY_UP: curses.KEY_DOWN,
    curses.KEY_DOWN: curses.KEY_UP,
    curses.KEY_LEFT: curses.KEY_RIGHT,
    curses.KEY_RIGHT: curses.KEY_LEFT,
}


def main(stdscr):
    # Setup
    curses.curs_set(0)
    curses.start_color()
    curses.use_default_colors()

    # Color pairs
    curses.init_pair(1, curses.COLOR_GREEN, -1)   # snake
    curses.init_pair(2, curses.COLOR_RED, -1)     # food
    curses.init_pair(3, curses.COLOR_YELLOW, -1)  # score / UI
    curses.init_pair(4, curses.COLOR_CYAN, -1)    # borders
    curses.init_pair(5, curses.COLOR_WHITE, -1)   # text

    # FIX: Use nodelay(True) alone and remove stdscr.timeout(120).
    # WHY: Previously, timeout(120) overrode nodelay(True) and caused getch() to return
    # immediately on any keypress, letting players speed-boost the snake by holding/mashing keys.
    # Pure non-blocking input lets us decouple key polling from movement timing via time.monotonic().
    stdscr.nodelay(True)

    h, w = stdscr.getmaxyx()

    # FIX: Wrap all text drawing in bounds-checked helpers with dynamic centering.
    # WHY: Hardcoded offsets like (w // 2 - 14) and unprotected addstr() calls crash with
    # curses.error when the terminal is narrow or resized mid-game.
    def safe_addstr(y, x, text, attr=0):
        if y < 0 or y >= h or x >= w:
            return
        if x < 0:
            text = text[-x:]
            x = 0
        max_len = w - x
        if max_len <= 0:
            return
        try:
            stdscr.addstr(y, x, text[:max_len], attr)
        except curses.error:
            pass

    def centered_addstr(y, text, attr=0):
        x = max(0, (w - len(text)) // 2)
        safe_addstr(y, x, text, attr)

    # FIX: Enforce a minimum terminal size at startup and after any terminal resize.
    # WHY: Playing or drawing UI inside a tiny window causes crashes or unplayable layouts.
    def ensure_min_size():
        nonlocal h, w
        while h < MIN_H or w < MIN_W:
            stdscr.erase()
            centered_addstr(h // 2 - 1, "Terminal too small!", curses.color_pair(2) | curses.A_BOLD)
            centered_addstr(h // 2, f"Need at least {MIN_W}x{MIN_H} (now {w}x{h})", curses.color_pair(5))
            centered_addstr(h // 2 + 1, "Resize window or press Q to quit", curses.color_pair(3))
            stdscr.refresh()
            stdscr.nodelay(False)
            key = stdscr.getch()
            stdscr.nodelay(True)
            if key in (ord('q'), ord('Q')):
                return False
            h, w = stdscr.getmaxyx()
        return True

    # FIX: Sample food from the exact list of empty cells instead of a 'while True' random loop.
    # WHY: A random retry loop slows down when the board gets full and hangs forever if the
    # player fills every cell. Returning None cleanly signals a win condition.
    def place_food(snake):
        snake_set = set(snake)
        empty_cells = [
            (y, x)
            for y in range(1, h - 1)
            for x in range(1, w - 1)
            if (y, x) not in snake_set
        ]
        if not empty_cells:
            return None
        return random.choice(empty_cells)

    def new_game():
        snk_x = max(4, w // 4)
        snk_y = h // 2
        # Store segments as tuples so they can be put into a set for O(1) lookup in place_food().
        snake = [
            (snk_y, snk_x),
            (snk_y, snk_x - 1),
            (snk_y, snk_x - 2),
        ]
        direction = curses.KEY_RIGHT
        score = 0
        food = place_food(snake)
        return snake, direction, score, food

    def draw_border():
        for x in range(w):
            try:
                stdscr.addch(0, x, '─', curses.color_pair(4))
                stdscr.addch(h - 1, x, '─', curses.color_pair(4))
            except curses.error:
                pass
        for y in range(h):
            try:
                stdscr.addch(y, 0, '│', curses.color_pair(4))
                stdscr.addch(y, w - 1, '│', curses.color_pair(4))
            except curses.error:
                pass
        try:
            stdscr.addch(0, 0, '┌', curses.color_pair(4))
            stdscr.addch(0, w - 1, '┐', curses.color_pair(4))
            stdscr.addch(h - 1, 0, '└', curses.color_pair(4))
            stdscr.addch(h - 1, w - 1, '┘', curses.color_pair(4))
        except curses.error:
            pass

    def render(snake, food, score, paused=False):
        stdscr.erase()
        draw_border()

        safe_addstr(0, 2, f" Score: {score} ", curses.color_pair(3) | curses.A_BOLD)
        if paused:
            centered_addstr(0, " PAUSED ", curses.color_pair(3) | curses.A_BOLD)

        if food is not None:
            try:
                stdscr.addch(food[0], food[1], '●', curses.color_pair(2) | curses.A_BOLD)
            except curses.error:
                pass

        for i, (y, x) in enumerate(snake):
            try:
                if i == 0:
                    stdscr.addch(y, x, '█', curses.color_pair(1) | curses.A_BOLD)
                else:
                    stdscr.addch(y, x, '▓', curses.color_pair(1))
            except curses.error:
                pass

        stdscr.refresh()

    def show_start_screen():
        nonlocal h, w
        while True:
            stdscr.erase()
            draw_border()
            centered_addstr(h // 2 - 3, "S N A K E", curses.color_pair(3) | curses.A_BOLD)
            centered_addstr(h // 2 - 1, "Arrow keys or WASD to move", curses.color_pair(5))
            centered_addstr(h // 2,     "P = Pause   Q = Quit", curses.color_pair(5))
            centered_addstr(h // 2 + 2, "Press any key to start", curses.color_pair(3))
            stdscr.refresh()

            stdscr.nodelay(False)
            key = stdscr.getch()
            stdscr.nodelay(True)

            # FIX: Handle KEY_RESIZE on the start screen instead of treating a resize as "any key".
            # WHY: Resizing the terminal emits KEY_RESIZE; ignoring it would abruptly launch the game
            # with stale dimensions.
            if key == curses.KEY_RESIZE:
                h, w = stdscr.getmaxyx()
                if not ensure_min_size():
                    return False
                continue
            if key in (ord('q'), ord('Q')):
                return False
            return True

    def show_end_screen(score, won=False):
        nonlocal h, w
        while True:
            title = f" YOU WIN!  •  Score: {score} " if won else f" GAME OVER  •  Score: {score} "
            color = curses.color_pair(1) if won else curses.color_pair(2)
            centered_addstr(h // 2 - 1, title, color | curses.A_BOLD)
            centered_addstr(h // 2 + 1, "Press R to restart  or  Q to quit", curses.color_pair(5))
            stdscr.refresh()

            stdscr.nodelay(False)
            key = stdscr.getch()
            stdscr.nodelay(True)

            if key == curses.KEY_RESIZE:
                h, w = stdscr.getmaxyx()
                if not ensure_min_size():
                    return False
                stdscr.erase()
                draw_border()
                continue
            if key in (ord('q'), ord('Q')):
                return False
            if key in (ord('r'), ord('R')):
                return True

    # ===== Main loop =====
    if not ensure_min_size():
        return
    if not show_start_screen():
        return

    snake, direction, score, food = new_game()
    # FIX: Track pending_dir separately from the last moved direction.
    # WHY: Validating turns against the last *moved* direction (not pending_dir) prevents rapid
    # two-key combos (e.g., UP then LEFT while moving RIGHT) from reversing into the snake's own neck
    # within a single frame.
    pending_dir = direction
    paused = False
    last_move = time.monotonic()

    render(snake, food, score, paused)

    while True:
        # FIX: Drain all buffered keypresses on each poll cycle without advancing the game tick.
        # WHY: Keeps controls responsive without letting held keys queue up input lag or accelerate
        # snake movement.
        quit_game = False
        resized = False
        pause_toggled = False

        while True:
            next_key = stdscr.getch()
            if next_key == -1:
                break
            if next_key == curses.KEY_RESIZE:
                resized = True
                continue
            if next_key in (ord('q'), ord('Q')):
                quit_game = True
                break
            if next_key in (ord('p'), ord('P')):
                paused = not paused
                pause_toggled = True
                if not paused:
                    # Reset tick timer on unpause so the snake doesn't jump forward immediately.
                    last_move = time.monotonic()
                continue
            if not paused and next_key in KEY_MAP:
                mapped_dir = KEY_MAP[next_key]
                if mapped_dir != OPPOSITE[direction]:
                    pending_dir = mapped_dir

        if quit_game:
            break

        # FIX: Dynamically handle terminal resizing mid-game.
        # WHY: Keeps h, w accurate, redraws borders cleanly, relocates food if pushed out of bounds,
        # and ends the round cleanly if the window shrinks over the snake instead of crashing.
        if resized:
            h, w = stdscr.getmaxyx()
            if not ensure_min_size():
                break
            snake_out_of_bounds = any(
                y <= 0 or y >= h - 1 or x <= 0 or x >= w - 1
                for y, x in snake
            )
            if snake_out_of_bounds:
                if not show_end_screen(score, won=False):
                    break
                snake, direction, score, food = new_game()
                pending_dir = direction
                paused = False
                last_move = time.monotonic()
                render(snake, food, score, paused)
                continue
            if food is not None and (food[0] <= 0 or food[0] >= h - 1 or food[1] <= 0 or food[1] >= w - 1):
                food = place_food(snake)
            render(snake, food, score, paused)

        if pause_toggled:
            render(snake, food, score, paused)

        if paused:
            time.sleep(0.01)  # Avoid burning CPU while paused
            continue

        # FIX: Use a fixed-timestep delay scaled by movement axis (1.6x slower vertically).
        # WHY: Decouples speed from keypresses (fixing the turbo-boost bug) and compensates for
        # terminal characters being roughly twice as tall as they are wide, making vertical and
        # horizontal speeds feel uniform.
        base_delay = max(0.04, 0.12 - (score * 0.004))
        delay = base_delay * 1.6 if pending_dir in (curses.KEY_UP, curses.KEY_DOWN) else base_delay

        now = time.monotonic()
        if now - last_move < delay:
            time.sleep(0.005)  # Keep CPU usage low between ticks
            continue

        last_move = now
        direction = pending_dir

        # Calculate new head
        head_y, head_x = snake[0]
        if direction == curses.KEY_DOWN:
            new_head = (head_y + 1, head_x)
        elif direction == curses.KEY_UP:
            new_head = (head_y - 1, head_x)
        elif direction == curses.KEY_LEFT:
            new_head = (head_y, head_x - 1)
        else:
            new_head = (head_y, head_x + 1)

        # FIX: Exclude the tail tip from self-collision checks when the snake is not eating food.
        # WHY: On a non-eating tick, the tail vacates its cell at the exact moment the head moves
        # forward. Checking `new_head in snake` before popping caused false deaths when chasing your tail.
        will_eat = (new_head == food)
        body_to_check = snake if will_eat else snake[:-1]

        if (new_head[0] in (0, h - 1) or
                new_head[1] in (0, w - 1) or
                new_head in body_to_check):
            if not show_end_screen(score, won=False):
                break
            snake, direction, score, food = new_game()
            pending_dir = direction
            paused = False
            last_move = time.monotonic()
            render(snake, food, score, paused)
            continue

        snake.insert(0, new_head)

        if will_eat:
            score += 1
            food = place_food(snake)
            # FIX: Handle winning the game when no empty cells remain for new food.
            # WHY: Prevents crashing on None food and rewards a full-board clear.
            if food is None:
                render(snake, food, score, paused)
                if not show_end_screen(score, won=True):
                    break
                snake, direction, score, food = new_game()
                pending_dir = direction
                paused = False
                last_move = time.monotonic()
                render(snake, food, score, paused)
                continue
        else:
            snake.pop()

        render(snake, food, score, paused)


if __name__ == "__main__":
    wrapper(main)
