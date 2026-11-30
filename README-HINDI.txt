HARSHA DOWNLOADER API - DEPLOYMENT PACKAGE

IMPORTANT:
- This project is packaged for a long-running Docker web service (for example Render).
- It is NOT a Vercel-ready serverless deployment. The current downloader uses background threads,
  in-memory job state and local temporary files. Vercel Functions are not a suitable host for this design.
- Use a host that permits media processing and confirm its acceptable-use policy before deploying.
- Use only content you own, have permission to download, or that the platform makes available for download.

DEPLOY ON RENDER:
1. Upload these files to a GitHub repository:
   app.py, requirements.txt, Dockerfile, render.yaml
2. In Render, create a new Blueprint or Docker Web Service from that repository.
3. Choose a plan with enough memory/disk and long-running request support. The render.yaml uses Starter.
4. After deploy, open https://YOUR-SERVICE.onrender.com/health
5. Swagger docs: https://YOUR-SERVICE.onrender.com/docs

PHP FRONTEND API_BASE:
Set API_BASE to the deployed service root, for example:
const API_BASE = 'https://YOUR-SERVICE.onrender.com';
Do not use 127.0.0.1, 0.0.0.0, or the Termux address.

CREDITS:
Every JSON response now includes:
{
  "credits": {
    "api": "presence 🔑",
    "Owner": "@invalidharsha",
    "telegram": "@HARSHA_CODES"
  }
}
Binary audio/video file responses are not modified.

LIMITATIONS / PRODUCTION NOTES:
- Job state is in memory; restarting or scaling to multiple instances loses/isolates jobs.
- Download files are stored on the service filesystem and may be lost on redeploy/restart unless
  the host provides and you configure persistent disk. For a multi-instance public API, move jobs
  to Redis/Postgres and files to object storage.
- Add API-key authentication, strict request quotas, domain allowlisting and SSRF protection
  before opening this service to public traffic.
- FFmpeg is installed by the Dockerfile for audio conversion.
