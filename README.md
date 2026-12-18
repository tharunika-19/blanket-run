# Blanket Run backend

Deploy:
```
sam build && sam deploy --guided --parameter-overrides ModelId=<enabled-bedrock-model-id>
curl -X POST $API/seed
curl -X POST $API/intake -d '{"message":"Secunderabad shelter needs 40 blankets by Saturday, very urgent"}'
curl $API/requests
curl -X POST $API/claim -d '{"id":"<id>","volunteer":"Asha"}'
curl -X POST $API/claim -d '{"id":"<id>","volunteer":"Ravi"}'   # 409 Already claimed
curl -X POST $API/cancel -d '{"id":"<id>"}'                      # agent reassigns
```
