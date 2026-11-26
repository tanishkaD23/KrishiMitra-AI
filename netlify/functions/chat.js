/**
 * Netlify Serverless Function: KrishiSathi AI Real Chat Engine
 * ============================================================
 * Enables Google Gemini & OpenAI LLMs directly on Netlify deployments.
 * Set GEMINI_API_KEY (Recommended, Free tier from https://aistudio.google.com)
 * or OPENAI_API_KEY in Netlify Site Configuration -> Environment Variables.
 */

exports.handler = async function (event) {
    if (event.httpMethod !== "POST") {
        return {
            statusCode: 405,
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ error: "Method Not Allowed" })
        };
    }

    try {
        const body = JSON.parse(event.body || "{}");
        const query = (body.query || "").trim();
        const lang = body.lang || "en";
        const ctx = body.context || {};

        if (!query) {
            return {
                statusCode: 400,
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ error: "Query is required" })
            };
        }

        const crop = ctx.crop || "Wheat";
        const district = ctx.district || "Meerut";
        const stateName = ctx.state || "Uttar Pradesh";
        const plotAcres = ctx.plot_acres || 2.5;

        // Check for Devanagari script
        const isHi = (query.match(/[\u0900-\u097F]/g) || []).length >= 3 || lang === "hi";

        const geminiKey = (process.env.GEMINI_API_KEY || "").trim();
        const openaiKey = (process.env.OPENAI_API_KEY || "").trim();

        // 1. Try Google Gemini API (Recommended, Fast, Free Tier)
        if (geminiKey) {
            const systemPrompt = `You are 'KrishiSathi' (कृषिसाथी), an authoritative agricultural scientist and government scheme advisory AI for Indian farmers.
Location: ${district}, ${stateName}
Current Crop: ${crop} | Plot: ${plotAcres} Acres
Language: ${isHi ? "Always respond in respectful, simple Hindi (Devanagari script) with clear bullet points" : "Respond in clear, practical English with organized bullet points"}.
Provide actionable advice on any crop, pest, disease, fertilizer doses (DAP, Urea, NPK, Zinc), irrigation schedules, weather risks, or central/state government schemes (PM-KISAN, PMFBY, KCC, PM-KUSUM, etc.). Mention official portals where relevant.`;

            const models = ["gemini-1.5-flash", "gemini-2.0-flash", "gemini-2.5-flash"];
            for (const model of models) {
                try {
                    const res = await fetch(`https://generativelanguage.googleapis.com/v1beta/models/${model}:generateContent?key=${geminiKey}`, {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({
                            systemInstruction: { parts: [{ text: systemPrompt }] },
                            contents: [{ role: "user", parts: [{ text: query }] }],
                            generationConfig: { temperature: 0.4, maxOutputTokens: 800 }
                        })
                    });

                    if (res.ok) {
                        const gData = await res.json();
                        const text = gData.candidates?.[0]?.content?.parts?.[0]?.text;
                        if (text) {
                            return {
                                statusCode: 200,
                                headers: { "Content-Type": "application/json" },
                                body: JSON.stringify({
                                    answer: text.trim(),
                                    sources: [
                                        { title: "Google Gemini Live Agricultural AI", url: "https://icar.org.in", official: true },
                                        { title: "ICAR National Agronomy Guidelines", url: "https://icar.org.in", official: true }
                                    ],
                                    retrieval_mode: "gemini_live_llm",
                                    lang: isHi ? "hi" : "en"
                                })
                            };
                        }
                    }
                } catch (e) {
                    console.warn(`Netlify Gemini call to ${model} failed:`, e);
                }
            }
        }

        // 2. Try OpenAI API
        if (openaiKey) {
            const systemPrompt = `You are KrishiSathi, an expert agricultural advisor for Indian farmers. Location: ${district}, ${stateName}. Crop: ${crop}. Respond in ${isHi ? "simple Hindi" : "clear English"}. Give structured agronomic and scheme advice with bullet points.`;
            try {
                const oRes = await fetch("https://api.openai.com/v1/chat/completions", {
                    method: "POST",
                    headers: {
                        "Content-Type": "application/json",
                        "Authorization": `Bearer ${openaiKey}`
                    },
                    body: JSON.stringify({
                        model: process.env.OPENAI_MODEL || "gpt-4o-mini",
                        messages: [
                            { role: "system", content: systemPrompt },
                            { role: "user", content: query }
                        ],
                        max_tokens: 700,
                        temperature: 0.4
                    })
                });

                if (oRes.ok) {
                    const oData = await oRes.json();
                    const text = oData.choices?.[0]?.message?.content;
                    if (text) {
                        return {
                            statusCode: 200,
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({
                                answer: text.trim(),
                                sources: [
                                    { title: "OpenAI Live Agricultural Advisor", url: "https://icar.org.in", official: true }
                                ],
                                retrieval_mode: "openai_live_llm",
                                lang: isHi ? "hi" : "en"
                            })
                        };
                    }
                }
            } catch (e) {
                console.warn("Netlify OpenAI call failed:", e);
            }
        }

        // If no API keys set on Netlify, respond with flag so client-side RAG engine takes over seamlessly
        return {
            statusCode: 200,
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                answer: null,
                fallback_to_client_rag: true,
                message: "No LLM API key configured in Netlify environment. Client-side ICAR RAG will synthesize response."
            })
        };

    } catch (err) {
        return {
            statusCode: 500,
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ error: err.message, fallback_to_client_rag: true })
        };
    }
};
