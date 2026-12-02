import logging

# Logger
# ------

# logging.basicConfig(stream=sys.stdout, level=logging.DEBUG)
logger = logging.getLogger(__name__)


# Workflow nodes
# --------------

# FIXME: implement the Populator node:
#        it should receive the architect's output, take it into its system prompt, and then produce a populated instance;
#        its output should be considered as the final output

# Graph builder
# -------------

# FIXME: implement the graph builder:
#        to avoid changing existing dependency implementation, provide the populator as an additional argument.
