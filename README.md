# Local AI Cloud Compute Gateway

An umbrelOS app (0.5.4 and 1.0+) between your AI programs and your local AI, such as Qwen4 35B-A3B in Ollama. Your local AI
answers first. A paid cloud model steps in only when your rules say so, and one switch turns the cloud off altogether.

## Using it

1. Enter the address of your local AI. Ollama on another computer has to listen to the network first: the app shows the command.
   The Umbrel must be able to reach that computer.
2. Compare the prices per million tokens and choose a model. Then enter an API key for that service.
3. Add each AI program under **Your AI programs** and give the program the address and key shown there, in place of your local AI's.
   Both the OpenAI-style API (`/v1/chat/completions`) and Ollama's own (`/api/chat`) work.
4. Press **Turn on**.

## When the cloud is used

- The request is too long for the local AI's context. The app estimates this, counts the context Ollama really loaded, and also
  notices when Ollama refuses a prompt as too long.
- The local AI can't be reached or fails, if it worked before at this address.
- The local AI is busy for longer than you want to wait (off at first).

Each rule can be turned off, and each program can be kept local. If the cloud can't be used, the local AI gets the request anyway.

## The switch and your money

- It starts off. Off, no prompt leaves through this app, and answers under way are cut. Price lists are still fetched.
- Before a request is sent, the most it can cost is booked against the 24-hour and 30-day limits ($1 and $10 at first). Requests
  that could pass a limit aren't sent. A request that broke off stays booked at an estimate that errs high.
- The limits only count what goes through this app. Set a limit at the service too.

## Services

Pearl Research, Runpod (its ready-made models, or your own Serverless vLLM endpoint), OpenRouter, DeepInfra, Novita, Chutes, and any
other OpenAI-compatible API. Prices are read from the services every 6 hours, except: Runpod publishes no list, so its prices are
built in (`server/providers.py`, with their date), and Pearl's are built in until you save a key. Your own Runpod endpoint is billed
by the second, so its token price is measured from your use. The app can't see the idle time Runpod bills.

OpenRouter is asked to use only hosts that don't keep prompts for training, and none dearer than twice the price shown.

## Privacy

Whatever goes to the cloud is read by the service you chose. The app keeps sizes and costs, never prompts or answers. API keys are
stored unencrypted in the app's data folder, readable only by the app, and are part of your Umbrel's backups. Port 2137 is plain HTTP
for your own network: don't forward it.

## Development

Python 3.12 standard library only. `server/gateway.py` decides and pays, `server/providers.py` knows the services and prices,
`server/convert.py` translates between the two APIs. Tests run against stand-ins, and in the image build:

    python3 -m unittest discover -s tests

Environment: `APP_PASSWORD` (required), `PUBLIC_API_PORT`, `DATA_DIR`, `PORT`, `API_PORT`. A `v*` tag builds and publishes the image.
