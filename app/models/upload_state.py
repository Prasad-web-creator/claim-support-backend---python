"""Uploads that New check has not confirmed yet.

A policy or prescription uploaded from New check is created with
``uploadPending: true`` and confirmed (``uploadPending: false``) only once the
upload, reading and questions have all finished. Until then it is left out of
every list and count, and maintenance removes it if it is never confirmed
(the app was closed, the connection dropped, or the person stopped the upload).
Records without the field (older uploads, typed prescriptions) are unaffected.
"""

NOT_PENDING = {"uploadPending": {"$ne": True}}
