"""Legacy LaTeX renderer adapter retained for compatibility imports."""


def generate_math_board(text: str) -> bytes:
    from plugins.arteta_render import text_to_tactical_board

    return text_to_tactical_board(text)
