# Predicting suitable prices for used cars

### Authors: 

<p>andikipbyte and leakyfreezer</p>

### The goal:

<p>A lot of us are buying used cars rather than new cars or trying to sell a used car ourselves, and it can be hard to determine if a price is fair for a car.</p>
<p>This is why we wanted to make a model that can predict a fair price for a used car based on its age, mileage, power, transmition type, fuel type, brand and model</p>

### About the project:

<p>We have two datasets: an ebay used car dataset, scraped in 2016, that originally contains around 370000 used car listings from Germany that we got from Kaggle and an auto24 dataset that we scraped ourselves during the last few weeks that contains about 25000 listings from Estonia.</p>
<p>There is a folder containing the files for the auto24 data and a folder for the ebay dataset.</p>
<p>In the auto24 folder auto24_data_cleaner_for_ebay_predictor.ipynb cleans the auto24 dataset, Auto24_data_test.ipynb is familiarizing and playing around with the data and auto24_pricepredictor.ipynb tests the first models for the auto24 dataset.</p>
<p>in the ebay folder ebayDatasetCleaning.ipynb does the cleaning for the ebay dataset, ebayGraphs.ipynb draws some graphs for the ebay data and the other two notebooks fit and predict the the models.</p>
<p>In the root folder there is also a file scv_format_aligner.ipynb that reformats the ebay dataset to match with the auto24 dataset so that the models can be trained on both datasets in the same way.</p>
<p>The scraper folder contains the python file for the scraper used to gather the auto24 data and the archive folder contains earlier versions of data cleaning and tests for different regression models.</p>


### Pipeline & How to Run

Execution Order (Step-by-Step)</p>

Step 1: Clean & Align the eBay Dataset (ebay/)</p>
Place the raw Kaggle dataset at ebay/autos.csv.</p>
Run ebay/ebayDatasetCleaning.ipynb to clean outliers (last 20 years, 500–60,000 EUR, models with >= 10 instances) and produce ebay/autos_clean.csv.</p>
Run scv_format_aligner.ipynb to translate German eBay categories to the English/Auto24 schema and output ebay/ebay_cleaned_english_auto24_format.csv.</p>
Step 2: Clean & Prepare the Auto24 Dataset (auto24/)</p>
Start from the latest scraped Auto24 wave:</p>
auto24/auto24_vehicles_nov25_wave3.csv (Wave 3), or</p>
auto24/auto24_vehicles_nov30_wave4.csv (Wave 4, includes trim and engine_liters).</p>
Run auto24/auto24_data_cleaner_for_ebay_predictor.ipynb to filter to passenger cars, apply the 20-year / 500–60,000 EUR bounds, normalize make/model, and output auto24/auto24_topredict_ebay.csv.</p>
Step 3: Train Stage 1 (eBay) & Generate Meta-Features</p>
Run ebay/Ebay_Booster_Tree_AK_v2.ipynb using:</p>
Training input: ebay/ebay_cleaned_english_auto24_format.csv</p>
Prediction input: auto24/auto24_topredict_ebay.csv</p>
This trains the HistGradientBoostingRegressor on eBay log(price) and saves the Auto24 dataset enriched with eBay meta-features (ebay_logprice_predicted, ebay_model_matched, ebay_model_count, </p>ebay_make_model_median_logprice, ebay_pred_vs_model_median) to auto24/auto24_ebay_predicted.csv.</p>
(Optional) Run ebay/Ebay_Booster_Tree_AK_v2_golf.ipynb to generate auto24/auto24_ebay_predicted_golf.csv for the VW Golf subset or adjust the make names directly in the jupyter notebook for desired model.</p>
Step 4: Train & Evaluate Stage 2 (Auto24)</p>
Baseline (no eBay features): Run auto24/auto24_baseline_prediction.ipynb on the cleaned Auto24 dataset.</p>
Stacked Transfer Model (proposed): Run auto24/auto24_pricepredictor_v2.ipynb using auto24/auto24_ebay_predicted.csv as input to train on Auto24 log(price) and evaluate EUR MAE, RMSE, MAPE, and R².</p>
(Optional) Run auto24/auto24_pricepredictor_v2_golf.ipynb on auto24/auto24_ebay_predicted_golf.csv.</p>
Experiment metrics are recorded in auto24/Benchmark values for MAE and RMSE.xlsx.</p>
