"""The ``/t2s/sync`` matcher service for DescribeAT.

The app already speaks the contract this service implements, so nothing
in the app has to change to use it: set ``VITE_T2S_URL`` to point here.

The service is deliberately thin. It decodes the recording, asks the
trained model what is playing, and answers in the shape the app parses.
Everything it knows comes from three files: a checkpoint, a catalogue
index and a catalogue file.
"""

__version__ = "0.1.0"

__all__ = ["__version__"]
