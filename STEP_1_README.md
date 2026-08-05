# Step 1: Get the backend running

Follow these commands one at a time in your terminal.

## 1. Open a terminal inside this `backend` folder
(After you download and unzip/save these files, `cd` into the `backend` folder.)

```
cd path/to/backend
```

## 2. Create a virtual environment (keeps this project's packages separate)

Mac/Linux:
```
python3 -m venv venv
source venv/bin/activate
```

Windows:
```
python -m venv venv
venv\Scripts\activate
```

You'll know it worked because you'll see `(venv)` at the start of your terminal line.

## 3. Install the two packages this app needs

```
pip install -r requirements.txt
```

## 4. Run the server

```
uvicorn main:app --reload
```

You should see something like:
```
Uvicorn running on http://127.0.0.1:8000
```

## 5. Check it in your browser

Open: http://127.0.0.1:8000
You should see: `{"message": "Hello! Your backend is alive."}`

Also open: http://127.0.0.1:8000/docs
This is FastAPI's auto-generated API documentation page — free, no work required. Take a screenshot of this, it's genuinely a nice thing to show in a portfolio.

## Stop here.

Once you see the hello message in your browser, come back and tell me "it worked" — and we'll add the next tiny piece (a real chat endpoint that talks to an actual LLM).

If you get an error at any step, copy-paste the exact error message here instead of trying to fix it yourself — that's faster.
