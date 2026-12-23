"""Request body parser."""

from rest_framework import parsers
from rest_framework.exceptions import ParseError


class JSONParser(parsers.JSONParser):
    def parse(self, stream, media_type=None, parser_context=None):
        try:
            return super().parse(stream, media_type, parser_context)
        except RecursionError:
            # NEDEN here and not in the error handler: only for the client's JSON is a
            # RecursionError a 400; anywhere else it is our bug and must stay a 500.
            raise ParseError("JSON is nested too deeply.") from None
