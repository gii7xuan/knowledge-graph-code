"""Queue consumers scoped to the experiment's explicitly selected source runs."""
from .repository import ReviewRepository,utc_now


class ScopedJobRepository(ReviewRepository):
    def __init__(self,database_path,*,run_ids):
        super().__init__(database_path)
        self.allowed_run_ids=tuple(dict.fromkeys(run_ids))
        if not self.allowed_run_ids:raise ValueError('explicit queue run scope is required')

    def claim_job(self,owner,*,lease_seconds=60,job_types=None,job_id=None):
        kinds=tuple(job_types or ('audit','auto_revise'))
        marks=','.join('?' for _ in self.allowed_run_ids)
        with self.connect() as connection:
            ids=[row[0] for row in connection.execute(
                "SELECT j.job_id FROM jobs j WHERE j.cancel_requested=0 AND "
                "(j.status='queued' OR (j.status='running' AND j.lease_expires_at<?)) "
                "AND j.job_type IN ("+','.join('?' for _ in kinds)+") AND ("
                "(j.job_type='auto_revise' AND EXISTS (SELECT 1 FROM auto_revision_tasks t "
                "JOIN candidates c ON c.candidate_id=t.candidate_id WHERE t.task_id=json_extract(j.payload_json,'$.task_id') "
                "AND c.run_id IN ("+marks+"))) OR "
                "(j.job_type='audit' AND json_extract(j.payload_json,'$.run_id') IN ("+marks+") "
                "AND NOT EXISTS (SELECT 1 FROM json_each(j.payload_json,'$.candidate_ids') i LEFT JOIN candidates c "
                "ON c.candidate_id=i.value WHERE c.candidate_id IS NULL OR c.run_id NOT IN ("+marks+"))) OR "
                "(j.job_type='ontology_extension' AND EXISTS (SELECT 1 FROM ontology_extension_subscriptions s "
                "JOIN candidates c ON c.candidate_id=s.candidate_id WHERE "
                "s.extension_id=json_extract(j.payload_json,'$.extension_id') AND s.status='active' "
                "AND c.current_revision=s.revision AND c.pending_extension_id=s.extension_id AND c.run_id IN ("+marks+")) "
                "AND NOT EXISTS (SELECT 1 FROM ontology_extension_subscriptions s LEFT JOIN candidates c "
                "ON c.candidate_id=s.candidate_id WHERE s.extension_id=json_extract(j.payload_json,'$.extension_id') "
                "AND s.status='active' AND (c.candidate_id IS NULL OR c.run_id NOT IN ("+marks+")))))"+
                (' AND j.job_id=?' if job_id else '')+" ORDER BY j.created_at LIMIT 10",
                (utc_now(),*kinds,*self.allowed_run_ids,*self.allowed_run_ids,*self.allowed_run_ids,
                 *self.allowed_run_ids,*self.allowed_run_ids,*([job_id] if job_id else [])))]
        for identity in ids:
            claimed=super().claim_job(owner,lease_seconds=lease_seconds,job_types=kinds,job_id=identity)
            if claimed:return claimed
        return None
