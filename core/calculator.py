"""Enter supported arithmetic in Windows Calculator and verify its display."""
import ast
import json
from fractions import Fraction
import operator
import re
import time

from .reasoning import NextAction


OPERATORS = {
    ast.Add: ('plusButton', operator.add),
    ast.Sub: ('minusButton', operator.sub),
    ast.Mult: ('multiplyButton', operator.mul),
    ast.Div: ('divideButton', operator.truediv),
}
DISPLAY_ID = 'CalculatorResults'
EXPRESSION_ID = 'CalculatorExpression'


def calculation(goal, *, simplify_groups=False):
    """Recognize a standalone calculation with a sequence Standard mode can enter."""
    goal = goal.replace(r'\*', '*')
    match = re.fullmatch(
        r'\s*(?:open\s+calculator\s+and\s+)?(?:calculate|compute)\s+'
        r'([0-9()+*/. \-]{1,80}?)\s*[.!?]?'
        r'(?:\s+Verify the displayed result\.)?'
        r'(?:\s+Do not claim success unless the result is visible\.)?\s*',
        goal, re.I,
    )
    if not match:
        return None
    expression = match[1].strip()

    def number(node):
        text = ast.get_source_segment(expression, node) or ''
        if not isinstance(node, ast.Constant) or not re.fullmatch(r'[0-9]{1,10}(?:\.[0-9]{1,8})?', text):
            raise ValueError('Unsupported operand')
        return text

    def stages(node):
        if isinstance(node, ast.BinOp) and type(node.op) in OPERATORS:
            first, steps, value = stages(node.left)
            if simplify_groups and not isinstance(node.right, ast.Constant):
                group = ast.get_source_segment(expression, node.right)
                value_to_enter = evaluate_expression(group)
                scaled = value_to_enter * 10**8
                if scaled.denominator != 1 or not 0 <= value_to_enter < 10**10:
                    raise ValueError('Grouped operand cannot be entered exactly')
                whole, decimal = divmod(scaled.numerator, 10**8)
                operand = f'{whole}.{decimal:08d}'.rstrip('0').rstrip('.')
            else:
                operand = number(node.right)
            button, operation = OPERATORS[type(node.op)]
            value = operation(value, Fraction(operand))
            return first, steps + [(button, operand, value)], value
        first = number(node)
        return first, [], Fraction(first)

    try:
        first, steps, _ = stages(ast.parse(expression, mode='eval').body)
    except (SyntaxError, ValueError, ZeroDivisionError):
        return None
    return (first, steps) if 1 <= len(steps) <= (12 if simplify_groups else 4) else None


def plan_calculator_expression(expression, value):
    scheduled = calculation(f'calculate {expression}', simplify_groups=True)
    if scheduled:
        return scheduled, ''
    numerator, denominator = value.numerator, value.denominator
    if abs(numerator) >= 10**10 or denominator >= 10**10:
        return None, ''
    equivalent = (f'(0-{abs(numerator)})/{denominator}' if numerator < 0
                  else f'{numerator}/{denominator}')
    return calculation(f'calculate {equivalent}'), equivalent


def math_question(goal, *, use_calculator=False):
    if re.search(r'\b(?:save|write|type|send|upload|search|click|copy|create|delete|move|rename|export)\b|https?://', goal, re.I):
        return False
    if not use_calculator and re.search(r'\b(?:open|launch|calculator|excel|notepad|chrome|vs code)\b', goal, re.I):
        return False
    return bool(raw_expression(goal) or re.search(
        r'\b(?:calculate|compute|evaluate|add|subtract|multiply|divide|percentage|sum|average|'
        r'discount|profit|ratio|total|how (?:much|many|long|far|fast|old)|remaining|left over|per cent|'
        r'perimeter|area|volume|speed|difference|convert|interest|power|exponent)\b',
        goal, re.I))


def raw_expression(goal):
    return re.fullmatch(
        r'\s*(?:(?:what is|what[’\x27]s|calculate|compute|evaluate)\s+)?'
        r'(?:the\s+)?(?:total\s+sum\s+of\s+)?([0-9()+*/. \-]{1,120})[?]?\s*',
        goal, re.I)


def evaluate_expression(expression):
    if not re.fullmatch(r'[0-9()+*/. \-]{1,120}', expression):
        raise ValueError('Unsupported expression')
    tree = ast.parse(expression, mode='eval')
    if sum(1 for _ in ast.walk(tree)) > 80:
        raise ValueError('Expression is too complex')

    def evaluate(node):
        if isinstance(node, ast.Constant):
            literal = ast.get_source_segment(expression, node) or ''
            if re.fullmatch(r'\d{1,12}(?:\.\d{1,10})?', literal):
                return Fraction(literal)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = evaluate(node.operand)
            return -value if isinstance(node.op, ast.USub) else value
        if isinstance(node, ast.BinOp) and type(node.op) in OPERATORS:
            return OPERATORS[type(node.op)][1](evaluate(node.left), evaluate(node.right))
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
            base, exponent = evaluate(node.left), evaluate(node.right)
            if (exponent.denominator == 1 and abs(exponent) <= 12
                    and max(base.numerator.bit_length(), base.denominator.bit_length()) <= 64):
                return base ** exponent.numerator
        raise ValueError('Unsupported arithmetic operation')

    return evaluate(tree.body)


def interpret_math(goal, provider, *, use_calculator=False, stopped=lambda: False, context=None):
    direct = raw_expression(goal)
    if direct:
        return direct[1].strip().rstrip('.'), '', ''
    calculator_rules = (
        'PunkOS handles opening or focusing Calculator and verifying its display. '
        'Return an expression using ordinary arithmetic precedence and explicit parentheses. '
        if use_calculator else '')
    rules = (
        'Use only numbers, parentheses and + - * / or ** for small integer powers. Ignore irrelevant numbers. '
        'If the question is ambiguous, missing data, non-arithmetic, or requires unrelated actions, '
        'return an empty expression and explain why. '
        'For a score percentage, the expression must evaluate to earned divided by possible times 100. '
        'For any percentage answer use unit %. Explain the chosen quantities without giving a final result. '
        + calculator_rules)
    schema = {'type': 'object', 'properties': {
        key: {'type': 'string'} for key in ('expression', 'unit', 'rationale')},
        'required': ['expression', 'unit', 'rationale']}

    def ask(instruction, payload, name):
        response = provider.call_with_schema(
            system_prompt=instruction + rules, user_text=payload, json_schema=schema,
            schema_name=name, schema_description='Return a complete arithmetic expression and its unit.')
        if response.error:
            return '', '', response.error
        data = response.parsed_json
        if not isinstance(data, dict) or any(not isinstance(data.get(key), str) for key in schema['required']):
            return '', '', 'The arithmetic plan was invalid.'
        return data['expression'].strip(), data['unit'].strip()[:32], data['rationale'].strip()[:500]

    question = goal if not context else json.dumps({
        'latest_question': goal, 'prior_question': context.request, 'prior_result': context.result,
    }, ensure_ascii=False)
    expression, unit, rationale = ask(
        'Translate the latest question into a numeric expression that yields the final requested quantity. '
        'Use prior data only to resolve references in the latest question. ',
        question, 'arithmetic_question')
    if not expression or stopped():
        return '', '', rationale
    return ask(
        'Independently solve for the quantity asked in the question, then compare with the candidate. '
        'Return the full corrected expression if the candidate computes an intermediate quantity, '
        'uses the wrong inputs, or disagrees with its explanation. A sum of earned points alone '
        'cannot answer a score percentage question. Return the candidate only if it fully answers the question. ',
        json.dumps({'question': question, 'candidate_expression': expression,
                    'candidate_unit': unit, 'candidate_explanation': rationale}),
        'arithmetic_review')


def _display(state):
    for element in state.elements:
        if element.automation_id == DISPLAY_ID:
            match = re.fullmatch(r'(?:Display is\s+)?(-?[0-9][0-9,]*(?:\.[0-9]+)?)',
                                 element.name.replace('−', '-'), re.I)
            if match:
                return match[1], Fraction(match[1].replace(',', ''))
    return '', None


def _expression(state):
    return next((e.name for e in state.elements if e.automation_id == EXPRESSION_ID), '')


def run_calculation(scheduled, state, perceive, execute, stopped, on_log, *, recover_focus=None):
    first, stages = scheduled
    initial_state = state
    handle = state.foreground_window_handle
    history = []
    focus_error = ('The original Calculator window could not be verified in the foreground. '
                   'No further calculation input was sent.')

    def matches(observed):
        return (observed is not None and observed.foreground_window_handle == handle
                and observed.foreground_process_id == initial_state.foreground_process_id)

    def observe(*, recover=False):
        observed = perceive()
        if (recover or not matches(observed)) and recover_focus is not None and not stopped():
            if not recover_focus(initial_state) or stopped():
                return None
            observed = perceive()
            if matches(observed):
                on_log('Original Calculator window verified. Continuing from a fresh observation.')
        return observed

    def buttons():
        return {e.automation_id: e for e in state.elements
                if e.role == 'ButtonControl' and e.is_enabled and e.is_interactive}

    required = {'clearButton', 'equalButton', *(button for button, _, _ in stages)}
    if not handle or _display(state)[1] is None or not required.issubset(buttons()):
        return False, 'Calculator controls or display could not be verified. No input was sent.', history

    def send(action):
        result = execute(action, state)
        history.append({'action': action.action_type, 'outcome': result.message, 'success': result.success})
        on_log(result.message)
        return result

    actions = [('clearButton', '', None), ('', first, None)]
    for button, operand, value in stages:
        actions.extend(((button, '', None), ('', operand, None), ('equalButton', '', value)))

    for button, operand, expected in actions:
        if stopped():
            return False, 'User stopped task', history
        for attempt in range(2):
            if stopped():
                return False, 'User stopped task', history
            if not matches(state):
                return False, focus_error, history
            if button:
                control = buttons().get(button)
                if control is None:
                    return False, 'A required Calculator button is no longer visible.', history
                action = NextAction('calculator_invoke', target_tag=control.tag)
            else:
                action = NextAction('type', text=operand)
            previous_expression = _expression(state) if expected is not None else ''
            result = send(action)
            if not result.focus_changed or attempt or recover_focus is None:
                break
            state = observe(recover=True)
        if not result.success:
            return False, result.message, history
        state = observe()
        if expected is None:
            continue
        for attempt in range(3):
            if stopped():
                return False, 'User stopped task', history
            if not matches(state):
                return False, focus_error, history
            displayed, actual = _display(state)
            current_expression = _expression(state)
            decimal_places = len(displayed.partition('.')[2])
            rounded_match = (actual is not None and expected.denominator != 1
                             and decimal_places >= 6
                             and abs(actual - expected) <= Fraction(1, 2 * 10 ** decimal_places))
            if ((actual == expected or rounded_match) and '=' in current_expression
                    and current_expression != previous_expression):
                break
            if attempt < 2:
                time.sleep(0.15)
                state = observe()
        else:
            return False, f'Calculator result could not be verified. Display read: {displayed or "unavailable"}.', history

    return True, f'Calculator display verified: {displayed}.', history
