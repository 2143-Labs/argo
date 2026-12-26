{{/*
The job spec shared by the sunspot-watch CronJobs: the image, DNS resolver pin,
security context and limits of cloud-tenants (workloads/cloud-tenants), plus a
240 s deadline that leaves room for each mode's timeout and one retry but stays
under five minutes, and a one-hour job history.
*/}}
{{- define "sunspot-watch.jobSpec" -}}
backoffLimit: 0
activeDeadlineSeconds: 240
ttlSecondsAfterFinished: 3600
template:
  metadata:
    annotations:
      checksum/script: {{ .root.Files.Get "files/watch.py" | sha256sum }}
  spec:
    restartPolicy: Never
    automountServiceAccountToken: false
    # Resolver pin: the IPv6 kube-dns ClusterIP (fd42:42:43::a) never answers
    # and breaks musl lookups.
    dnsPolicy: None
    dnsConfig:
      nameservers:
        - 10.43.0.10
      searches:
        - sunspot-watch.svc.cluster.local
        - svc.cluster.local
        - cluster.local
      options:
        - name: ndots
          value: "5"
    securityContext:
      runAsNonRoot: true
      runAsUser: 65534
    containers:
      - name: watch
        image: {{ .root.Values.image }}
        command: ["python3", "/app/watch.py", {{ .mode | quote }}]
        env:
          - name: PYTHONDONTWRITEBYTECODE
            value: "1"
          {{- if eq .mode "up" }}
          - name: WATCH_HEALTHZ_URLS
            value: {{ join "," .root.Values.up.healthz | quote }}
          - name: WATCH_ME_URL
            value: {{ .root.Values.up.me_url | quote }}
          - name: WATCH_ME_STATUS
            value: {{ .root.Values.up.me_status | quote }}
          - name: WATCH_SITE_URL
            value: {{ .root.Values.up.site_url | quote }}
          - name: WATCH_SITE_STATUS
            value: {{ .root.Values.up.site_status | quote }}
          - name: WATCH_UP_TIMEOUT_SECS
            value: {{ .root.Values.up.timeout_secs | quote }}
          - name: WATCH_UP_RETRY_WAIT_SECS
            value: {{ .root.Values.up.retry_wait_secs | quote }}
          {{- else if eq .mode "database" }}
          - name: WATCH_PARTS_URL
            value: {{ .root.Values.database.parts_url | quote }}
          - name: WATCH_DB_TIMEOUT_SECS
            value: {{ .root.Values.database.timeout_secs | quote }}
          - name: WATCH_DB_RETRY_WAIT_SECS
            value: {{ .root.Values.database.retry_wait_secs | quote }}
          - name: WATCH_DB_MAX_MS
            value: {{ .root.Values.database.max_ms | int64 | quote }}
          - name: WATCH_DB_MAX_BYTES
            value: {{ .root.Values.database.max_bytes | int64 | quote }}
          - name: WATCH_DB_MAX_BACKUP_AGE_SECS
            value: {{ .root.Values.database.max_backup_age_secs | int64 | quote }}
          {{- else if eq .mode "certificates" }}
          - name: WATCH_CERT_HOSTS
            value: {{ join "," .root.Values.certificates.hosts | quote }}
          - name: WATCH_CERT_MIN_DAYS
            value: {{ .root.Values.certificates.min_days | quote }}
          - name: WATCH_CERT_TIMEOUT_SECS
            value: {{ .root.Values.certificates.timeout_secs | quote }}
          - name: WATCH_TESTFLIGHT_EXPIRES_UTC
            value: {{ .root.Values.certificates.testflight_expires_utc | quote }}
          {{- else if eq .mode "test" }}
          - name: WATCH_TEST_URL
            value: {{ printf "%s%s" (trimSuffix "/" .root.Values.test.base_url) .root.Values.test.path | quote }}
          - name: WATCH_TEST_TIMEOUT_SECS
            value: {{ .root.Values.test.timeout_secs | quote }}
          - name: WATCH_TEST_RETRY_WAIT_SECS
            value: {{ .root.Values.test.retry_wait_secs | quote }}
          {{- end }}
        securityContext:
          allowPrivilegeEscalation: false
          readOnlyRootFilesystem: true
        volumeMounts:
          - name: app
            mountPath: /app
            readOnly: true
          - name: tmp
            mountPath: /tmp
        resources:
          requests:
            cpu: "10m"
            memory: "32Mi"
          limits:
            cpu: "200m"
            memory: "128Mi"
    volumes:
      - name: app
        configMap:
          name: watch
      - name: tmp
        emptyDir: {}
{{- end }}
