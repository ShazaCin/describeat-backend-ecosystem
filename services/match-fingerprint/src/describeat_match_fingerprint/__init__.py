"""An on-demand fingerprinter for the DescribeAT catalogue.

Adding a title to the catalogue should cost one title's worth of work,
not a rebuild of everything. This package embeds a single title's
reference audio with the trained model and adds it to the catalogue
index that the matcher service searches.

The write is atomic, so a matcher reading the index while it is being
changed sees either the old index or the new one, never half of each.

See the service's README for the commands and the deployment model.
"""

__version__ = "0.1.0"
