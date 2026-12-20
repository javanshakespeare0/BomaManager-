web: flask --app app db upgrade && gunicorn --bind 0.0.0.0:$PORT --workers 3 --timeout 120 app:app
