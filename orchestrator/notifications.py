"""Completion notifications stay in the local audit log."""
def enqueue(conn, job):
    from . import db
    db.audit('completed', '入库已完成', str(job['id']), {'title': job['title']}, conn=conn)
